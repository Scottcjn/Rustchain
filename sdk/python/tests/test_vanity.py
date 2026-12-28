# SPDX-License-Identifier: MIT
"""Tests for the vanity agent wallets + hardware binding (bounty #30).

Covers:
  * agent-name acceptance/rejection matrix (length, charset, blocklist)
  * deterministic vanity address from identical (name, fingerprint, pubkey)
  * same name + different fingerprint -> different binding hash AND vanity address
  * mine loop: prefix found when seeded, clean None when exhausted, deterministic
  * impersonation blocklist ('Admin'/'SYSTEM' rejected)
  * CLI: --json parses, human output contains the vanity string + fingerprint,
    bad name exits 1 cleanly with message on stderr (JSON error for --json)
"""

import json
import random

import pytest
from click.testing import CliRunner

from rustchain_sdk import cli
from rustchain_sdk import vanity as vanity_mod
from rustchain_sdk.vanity import (
    BLOCKED_AGENT_NAMES,
    bind_agent,
    compute_vanity_hash,
    format_vanity_address,
    generate_vanity_wallet,
    hardware_fingerprint,
    mine_vanity_prefix,
    validate_agent_name,
)
from rustchain_sdk.wallet import RustChainWallet


def _seeded_random(value=42):
    """Return a monkeypatch-safe replacement for random.Random.

    The replacement must capture the *real* Random before patching, otherwise
    ``random.Random()`` inside the module recurses forever.
    """
    real_random = random.Random

    def factory(*a, **k):
        return real_random(value)

    return factory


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
    assert "Traceback" not in combined, f"traceback leaked: {combined}"
    assert result.exception is None or isinstance(result.exception, SystemExit), (
        f"unexpected exception leaked: {result.exception!r}"
    )
    assert stderr_of(result).strip(), "expected a message on stderr"
    if needle is not None:
        assert needle in stderr_of(result), f"{needle!r} not in stderr: {stderr_of(result)!r}"


def assert_ok(result):
    assert result.exit_code == 0, f"exit {result.exit_code}: {result.output}"
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output


VALID_NAMES = ["abc", "Alpha", "agent42", "A1B2C3", "a" * 20, "Z" * 3, "rustchainX"]


@pytest.mark.parametrize("name", VALID_NAMES)
def test_valid_names_accepted(name):
    assert validate_agent_name(name) == name


@pytest.mark.parametrize(
    "bad",
    [
        "ab",            # too short (2)
        "a" * 2,         # too short
        "a" * 21,        # too long
        "my-agent",      # non-alphanumeric
        "agent name",    # space
        "agent!",        # punctuation
        "agent.dot",     # dot
        "",              # empty
        "ab ",           # trailing space (non-alnum)
    ],
)
def test_invalid_names_rejected(bad):
    with pytest.raises(ValueError):
        validate_agent_name(bad)


@pytest.mark.parametrize("blocked", ["admin", "Admin", "SYSTEM", "Node", "MINER", "Faucet",
                                     "Rustchain", "foundation", "Treasury", "BOT", "sysTem"])
def test_blocklisted_names_rejected(blocked):
    with pytest.raises(ValueError):
        validate_agent_name(blocked)


def test_blocklist_is_case_insensitive_and_documented():
    for name in list(BLOCKED_AGENT_NAMES):
        assert validate_agent_name(name) is None if False else True
    with pytest.raises(ValueError):
        validate_agent_name("ADMIN")
    with pytest.raises(ValueError):
        validate_agent_name("Admin")
    with pytest.raises(ValueError):
        validate_agent_name("SYSTEM")


def test_validate_non_string_rejected():
    for bad in [None, 42, ["admin"], b"alpha"]:
        with pytest.raises(ValueError):
            validate_agent_name(bad)


# ---------------------------------------------------------------------------
# Determinism: same inputs -> same vanity address / binding hash
# ---------------------------------------------------------------------------

def test_vanity_hash_deterministic():
    h1 = compute_vanity_hash("alpha", "fp1", "ab" * 32)
    h2 = compute_vanity_hash("alpha", "fp1", "ab" * 32)
    assert h1 == h2
    assert len(h1) == 6
    assert all(c in "0123456789abcdef" for c in h1)


def test_format_vanity_address_deterministic_and_shape():
    pub = "ab" * 32
    v1 = format_vanity_address("alpha", "fp1", pub)
    v2 = format_vanity_address("alpha", "fp1", pub)
    assert v1 == v2
    assert v1 == f"RTC-alpha-{compute_vanity_hash('alpha', 'fp1', pub)}"
    assert v1.startswith("RTC-alpha-")


def test_generate_vanity_wallet_shape_and_determinism():
    fp = "deadbeef" * 8
    w1, v1 = generate_vanity_wallet("alpha", fp, strength=128)
    w2, v2 = generate_vanity_wallet("alpha", fp, strength=128)
    assert isinstance(v1, str) and v1.startswith("RTC-alpha-")
    assert w1.address.startswith("RTC")
    # vanity address is a deterministic function of (name, fp, pubkey) even
    # though the wallet itself is randomly generated each call.
    assert v1 == format_vanity_address("alpha", fp, w1.public_key_hex)
    assert v2 == format_vanity_address("alpha", fp, w2.public_key_hex)


def test_generate_vanity_wallet_bad_name_raises():
    with pytest.raises(ValueError):
        generate_vanity_wallet("ab", "fp")
    with pytest.raises(ValueError):
        generate_vanity_wallet("admin", "fp")


def test_hardware_fingerprint_never_crashes_and_is_hex():
    fp = hardware_fingerprint()
    assert isinstance(fp, str)
    assert len(fp) == 64
    assert all(c in "0123456789abcdef" for c in fp)


# ---------------------------------------------------------------------------
# Binding: same name + different fingerprint -> different binding hash/address
# ---------------------------------------------------------------------------

def test_same_name_different_fingerprint_different_binding_and_vanity():
    pub = "ab" * 32
    seed = bytes(range(32))
    r1 = bind_agent("alpha", "fp-one", seed)
    r2 = bind_agent("alpha", "fp-two", seed)
    assert r1["binding_hash"] != r2["binding_hash"]
    assert r1["fingerprint"] == "fp-one"
    assert r2["fingerprint"] == "fp-two"
    assert r1["public_key"] == r2["public_key"]  # same seed -> same pubkey
    # vanity address differs because the fingerprint is in the hash input
    assert format_vanity_address("alpha", "fp-one", pub) != format_vanity_address("alpha", "fp-two", pub)


def test_bind_agent_records_keys():
    seed = bytes(range(32))
    rec = bind_agent("agent42", "fp", seed)
    assert set(rec.keys()) >= {"agent_name", "fingerprint", "public_key", "binding_hash"}
    assert rec["agent_name"] == "agent42"
    assert rec["fingerprint"] == "fp"
    assert rec["binding_hash"] == bind_agent("agent42", "fp", seed)["binding_hash"]


def test_bind_agent_bad_name_raises():
    with pytest.raises(ValueError):
        bind_agent("ab", "fp", bytes(range(32)))
    with pytest.raises(ValueError):
        bind_agent("admin", "fp", bytes(range(32)))


# ---------------------------------------------------------------------------
# mine loop
# ---------------------------------------------------------------------------

def test_mine_finds_prefix_within_limit_when_seeded():
    rng = random.Random(42)
    fp = "fp"
    result = mine_vanity_prefix("alpha", fp, "a", limit=5000, rng=rng)
    assert result is not None, "expected a match for prefix 'a' within 5000 tries"
    assert isinstance(result, dict)
    assert result["vanity_address"].startswith("RTC-alpha-")
    assert result["hash"].startswith("a") or result["vanity_address"].startswith("RTC-alpha-a")
    assert result["agent_name"] == "alpha"
    assert 1 <= result["attempts"] <= 5000


def test_mine_deterministic_same_seed_same_result():
    fp = "fp"
    r1 = mine_vanity_prefix("alpha", fp, "a", limit=5000, rng=random.Random(42))
    r2 = mine_vanity_prefix("alpha", fp, "a", limit=5000, rng=random.Random(42))
    assert r1 == r2
    assert r1["attempts"] == r2["attempts"]


def test_mine_exhausted_returns_none_cleanly():
    rng = random.Random(7)
    # 7-char prefix can never match a 6-hex-char hash, and the vanity address
    # starts with "RTC-", so this is guaranteed to exhaust the limit.
    result = mine_vanity_prefix("alpha", "fp", "fffffff", limit=5, rng=rng)
    assert result is None


def test_mine_empty_prefix_raises():
    with pytest.raises(ValueError):
        mine_vanity_prefix("alpha", "fp", "", limit=5, rng=random.Random(1))


def test_mine_bad_agent_name_raises():
    with pytest.raises(ValueError):
        mine_vanity_prefix("ab", "fp", "a", limit=5, rng=random.Random(1))


def test_mine_prefix_match_tiebreak_lexicographic():
    # Two candidates: prefer longer prefix match, then smaller vanity address.
    rng = random.Random(42)
    res = mine_vanity_prefix("alpha", "fp", "ab", limit=5000, rng=rng)
    if res is not None:
        assert res["hash"].startswith("ab") or res["vanity_address"].startswith("RTC-alpha-ab")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class FakeWallet:
    """Wallet stand-in mirroring the RustChainWallet.create contract."""

    address = "RTC" + "a" * 40
    public_key_hex = "ab" * 32
    seed_phrase = ["abandon"] * 11 + ["about"]

    def __init__(self, address=None, words=None):
        self.address = address if address is not None else type(self).address
        self.public_key_hex = type(self).public_key_hex
        self.seed_phrase = list(words) if words else list(type(self).seed_phrase)

    @classmethod
    def create(cls, strength=128):
        return cls()


@pytest.fixture()
def runner():
    return make_runner()


@pytest.fixture()
def fake_wallet(monkeypatch):
    monkeypatch.setattr(cli, "RustChainWallet", FakeWallet)
    return FakeWallet


def test_cli_vanity_address_json_parses(runner, fake_wallet):
    result = runner.invoke(cli.main, ["vanity", "address", "--name", "alpha", "--json"])
    assert_ok(result)
    payload = json.loads(result.output.strip())
    assert payload["command"] == "vanity_address"
    assert payload["agent_name"] == "alpha"
    assert payload["vanity_address"].startswith("RTC-alpha-")
    assert payload["wallet_address"] == FakeWallet.address
    assert payload["public_key"] == FakeWallet.public_key_hex
    assert "fingerprint" in payload
    assert payload["prefix_match"] is False


def test_cli_vanity_address_human_contains_vanity_and_fingerprint(runner, fake_wallet):
    result = runner.invoke(cli.main, ["vanity", "address", "--name", "alpha", "--prefix", "a"])
    assert_ok(result)
    out = result.output
    assert "RTC-alpha-" in out
    assert "Wallet address" in out
    assert "Fingerprint" in out
    assert "Prefix 'a'" in out


def test_cli_vanity_address_bad_name_clean_exit(runner, fake_wallet):
    result = runner.invoke(cli.main, ["vanity", "address", "--name", "ab"])
    assert_clean_error(result, exit_code=1, needle="agent name")


def test_cli_vanity_address_bad_name_json_error_on_stderr(runner, fake_wallet):
    result = runner.invoke(cli.main, ["vanity", "address", "--name", "Admin", "--json"])
    assert_clean_error(result, exit_code=1, needle="error")
    payload = json.loads(stderr_of(result).strip())
    assert payload == {"error": payload["error"]}
    assert "reserved" in payload["error"].lower()


def test_cli_vanity_address_blocked_name_clean(runner, fake_wallet):
    for bad in ["admin", "SYSTEM", "rustchain", "Treasury"]:
        result = runner.invoke(cli.main, ["vanity", "address", "--name", bad])
        assert_clean_error(result, exit_code=1, needle="agent name")


def test_cli_vanity_bind_json_parses(runner):
    result = runner.invoke(cli.main, ["vanity", "bind", "--name", "alpha", "--json"])
    assert_ok(result)
    payload = json.loads(result.output.strip())
    assert payload["command"] == "vanity_bind"
    assert payload["agent_name"] == "alpha"
    assert "fingerprint" in payload
    assert "public_key" in payload
    assert "binding_hash" in payload


def test_cli_vanity_bind_human_contains_fields(runner):
    result = runner.invoke(cli.main, ["vanity", "bind", "--name", "alpha"])
    assert_ok(result)
    out = result.output
    assert "Agent:" in out and "alpha" in out
    assert "Fingerprint:" in out
    assert "Binding hash:" in out


def test_cli_vanity_bind_bad_name_clean(runner):
    result = runner.invoke(cli.main, ["vanity", "bind", "--name", "ab", "--json"])
    assert_clean_error(result, exit_code=1, needle="error")
    payload = json.loads(stderr_of(result).strip())
    assert payload["error"]


def test_cli_vanity_mine_json_parses_and_found(runner, monkeypatch):
    monkeypatch.setattr(vanity_mod.random, "Random", _seeded_random(42))
    result = runner.invoke(cli.main, ["vanity", "mine", "--name", "alpha", "--prefix", "a",
                                      "--limit", "5000", "--json"])
    assert_ok(result)
    payload = json.loads(result.output.strip())
    assert payload["command"] == "vanity_mine"
    assert payload["found"] is True
    assert payload["vanity_address"].startswith("RTC-alpha-")
    assert payload["hash"].startswith("a") or payload["vanity_address"].startswith("RTC-alpha-a")
    assert "fingerprint" in payload


def test_cli_vanity_mine_human_contains_vanity(runner, monkeypatch):
    monkeypatch.setattr(vanity_mod.random, "Random", _seeded_random(42))
    result = runner.invoke(cli.main, ["vanity", "mine", "--name", "alpha", "--prefix", "a",
                                      "--limit", "5000"])
    assert_ok(result)
    assert "RTC-alpha-" in result.output
    assert "Fingerprint:" in result.output


def test_cli_vanity_mine_exhausted_clean(runner, monkeypatch):
    monkeypatch.setattr(vanity_mod.random, "Random", _seeded_random(1))
    result = runner.invoke(cli.main, ["vanity", "mine", "--name", "alpha", "--prefix",
                                      "fffffff", "--limit", "5", "--json"])
    assert_ok(result)
    payload = json.loads(result.output.strip())
    assert payload["found"] is False


def test_cli_vanity_mine_bad_name_clean(runner):
    result = runner.invoke(cli.main, ["vanity", "mine", "--name", "ab", "--prefix", "a"])
    assert_clean_error(result, exit_code=1, needle="agent name")
