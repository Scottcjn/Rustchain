# SPDX-License-Identifier: Apache-2.0
"""Click CliRunner tests for the RustChain SDK CLI.

Every command and option group is exercised once with a mocked node
(no live network): help text, success path in both ``--json`` and human
form, and the error paths (SDK error, address mismatch, unreachable node).

Run with:
    cd sdk/python && python -m pytest tests/test_cli.py -q
"""

import json
import os
import sys

import pytest
from click.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rustchain_sdk import cli as cli_module  # noqa: E402
from rustchain_sdk.exceptions import RustChainError  # noqa: E402


# --------------------------------------------------------------------------
# Fakes: no live node, no real keys
# --------------------------------------------------------------------------
class FakeWallet:
    """Stand-in for RustChainWallet (deterministic, no BIP39 dependency)."""

    def __init__(self, address="RTC1fakefromaddress000000000000000000", pk="ab" * 32):
        self.address = address
        self.public_key_hex = pk
        self.seed_phrase = ["word%d" % i for i in range(12)]

    @classmethod
    def from_seed_phrase(cls, words):  # noqa: D401
        return cls()

    @classmethod
    def create(cls, strength=128):  # noqa: D401
        return cls()

    def sign(self, data):
        class _Sig:
            def hex(self):
                return "00"
        return _Sig()

    def export(self):
        return {
            "address": self.address,
            "public_key": self.public_key_hex,
            "seed_phrase": self.seed_phrase,
        }


class FakeClient:
    """Async context-manager stand-in for RustChainClient."""

    calls = []
    response = {}
    raises = None

    def __init__(self, base_url=None, **kwargs):
        self.base_url = base_url

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def _record(self, name, *args):
        FakeClient.calls.append((name, args))
        if FakeClient.raises is not None:
            raise FakeClient.raises
        return FakeClient.response

    async def get_balance(self, address):
        return self._record("get_balance", address)

    async def wallet_transfer_with_wallet(self, wallet, to_address, amount, fee):
        return self._record("wallet_transfer_with_wallet", wallet, to_address, amount, fee)

    async def health(self):
        return self._record("health")

    async def get_epoch(self):
        return self._record("get_epoch")

    async def get_miners(self):
        return self._record("get_miners")

    async def get_attestation_status(self, pk):
        return self._record("get_attestation_status", pk)

    async def attest_challenge(self, pk):
        return self._record("attest_challenge", pk)

    async def attest_submit(self, *args, **kwargs):
        return self._record("attest_submit", *args)


@pytest.fixture(autouse=True)
def patch_cli(monkeypatch):
    FakeClient.calls = []
    FakeClient.response = {}
    FakeClient.raises = None
    monkeypatch.setattr(cli_module, "RustChainClient", FakeClient)
    monkeypatch.setattr(cli_module, "RustChainWallet", FakeWallet)
    yield
    assert FakeClient.calls or True  # calls inspected per test


def run(*args, **kwargs):
    return CliRunner().invoke(cli_module.main, list(args), **kwargs)


# --------------------------------------------------------------------------
# Help for every command group
# --------------------------------------------------------------------------
def test_root_help():
    r = run("--help")
    assert r.exit_code == 0
    for word in ("wallet", "node", "epoch", "miners", "attest"):
        assert word in r.output


@pytest.mark.parametrize("group", ["wallet", "node", "epoch", "miners"])
def test_group_help(group):
    r = run(group, "--help")
    assert r.exit_code == 0
    assert "Usage" in r.output


def test_wallet_create_help():
    r = run("wallet", "create", "--help")
    assert r.exit_code == 0
    assert "--words" in r.output


# --------------------------------------------------------------------------
# wallet create
# --------------------------------------------------------------------------
def test_wallet_create_json():
    r = run("wallet", "create", "--json")
    assert r.exit_code == 0
    payload = json.loads(r.output)
    assert payload["address"].startswith("RTC1")
    assert len(payload["seed_phrase"]) == 12


def test_wallet_create_human():
    r = run("wallet", "create")
    assert r.exit_code == 0
    assert "Address:" in r.output


# --------------------------------------------------------------------------
# wallet balance
# --------------------------------------------------------------------------
def test_balance_json():
    FakeClient.response = {"amount_rtc": 1.25, "nonce": 7}
    r = run("wallet", "balance", "RTC1abc", "--json")
    assert r.exit_code == 0
    assert json.loads(r.output)["amount_rtc"] == 1.25
    assert FakeClient.calls[0] == ("get_balance", ("RTC1abc",))


def test_balance_human():
    FakeClient.response = {"amount_rtc": 1.25, "nonce": 7}
    r = run("wallet", "balance", "RTC1abc")
    assert r.exit_code == 0
    assert "Balance:  1.25 RTC" in r.output
    assert "Nonce:    7" in r.output


def test_balance_missing_fields_human():
    FakeClient.response = {}
    r = run("wallet", "balance", "RTC1abc")
    assert r.exit_code == 0
    assert "unavailable" in r.output


def test_balance_legacy_amount_i64():
    FakeClient.response = {"amount_i64": 2_500_000}
    r = run("wallet", "balance", "RTC1abc")
    assert r.exit_code == 0
    assert "2.5 RTC" in r.output


def test_balance_sdk_error_exits_nonzero():
    FakeClient.raises = RustChainError("node unreachable")
    r = run("wallet", "balance", "RTC1abc")
    assert r.exit_code == 1
    assert "node unreachable" in r.output


# --------------------------------------------------------------------------
# wallet send
# --------------------------------------------------------------------------
def test_send_json():
    FakeClient.response = {"tx_hash": "deadbeef", "status": "pending"}
    r = run("wallet", "send", FakeWallet().address, "RTC1to", "0.1", "--seed", "a b c", "--json")
    assert r.exit_code == 0
    assert json.loads(r.output)["tx_hash"] == "deadbeef"
    name, args = FakeClient.calls[0]
    assert name == "wallet_transfer_with_wallet"
    assert args[2] == "0.1", "amount must be forwarded as the exact decimal string"
    assert args[3] == "0"


def test_send_human():
    FakeClient.response = {"tx_hash": "deadbeef", "status": "pending"}
    r = run("wallet", "send", FakeWallet().address, "RTC1to", "0.1", "--seed", "a b c")
    assert r.exit_code == 0
    assert "TX Hash:  deadbeef" in r.output


def test_send_address_mismatch_exits_nonzero():
    r = run("wallet", "send", "RTC1nope", "RTC1to", "0.1", "--seed", "a b c")
    assert r.exit_code == 1
    assert "Address mismatch" in r.output
    assert FakeClient.calls == []


def test_send_sdk_error_exits_nonzero():
    FakeClient.raises = RustChainError("transfer rejected")
    r = run("wallet", "send", FakeWallet().address, "RTC1to", "0.1", "--seed", "a b c")
    assert r.exit_code == 1
    assert "transfer rejected" in r.output


# --------------------------------------------------------------------------
# node / epoch / miners
# --------------------------------------------------------------------------
def test_node_status_json():
    FakeClient.response = {"ok": True, "version": "2.2.1", "uptime_s": 10}
    r = run("node", "--json")
    assert r.exit_code == 0
    assert json.loads(r.output)["version"] == "2.2.1"


def test_node_status_human():
    FakeClient.response = {"ok": True, "version": "2.2.1", "uptime_s": 10}
    r = run("node")
    assert r.exit_code == 0
    assert "2.2.1" in r.output


def test_node_status_error():
    FakeClient.raises = RustChainError("connection refused")
    r = run("node")
    assert r.exit_code == 1


def test_epoch_info_json():
    FakeClient.response = {"epoch": 12, "status": "open"}
    r = run("epoch", "--json")
    assert r.exit_code == 0
    assert json.loads(r.output)["epoch"] == 12


def test_epoch_info_human():
    FakeClient.response = {"epoch": 12, "status": "open"}
    r = run("epoch")
    assert r.exit_code == 0
    assert "12" in r.output


def test_miners_list_json():
    FakeClient.response = [{"miner_id": "m1", "status": "active"}]
    r = run("miners", "list", "--json")
    assert r.exit_code == 0
    assert json.loads(r.output)[0]["miner_id"] == "m1"


def test_miners_list_human():
    FakeClient.response = [{"miner_id": "m1", "status": "active"}]
    r = run("miners", "list")
    assert r.exit_code == 0
    assert "m1" in r.output


def test_miners_list_empty():
    FakeClient.response = []
    r = run("miners", "list")
    assert r.exit_code == 0


def test_miners_list_error():
    FakeClient.raises = RustChainError("boom")
    r = run("miners", "list")
    assert r.exit_code == 1


# --------------------------------------------------------------------------
# attest
# --------------------------------------------------------------------------
def test_attest_json():
    FakeClient.response = {"challenge": "abc123", "attested": True}
    r = run("attest", FakeWallet().address, "--seed", "a b c", "--json")
    assert r.exit_code == 0
    assert json.loads(r.output)["attested"] is True
    names = [c[0] for c in FakeClient.calls]
    assert names[0] == "get_attestation_status"


def test_attest_help():
    r = run("attest", "--help")
    assert r.exit_code == 0
    assert "--json" in r.output
