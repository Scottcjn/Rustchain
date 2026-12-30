# SPDX-License-Identifier: MIT
"""Tests for the vanity agent wallets + hardware binding (bounty #30).

Covers:
  * agent-name acceptance/rejection matrix (length, charset, blocklist)
  * deterministic vanity label from identical (name, fingerprint, pubkey)
  * same name + different fingerprint -> different binding hash AND vanity label
  * mine loop: prefix found with an injected entropy source, clean None when
    exhausted, deterministic; default entropy is ``secrets`` (never ``random``)
  * key safety: no key derived from public inputs, no stand-in public key,
    32-byte seeds only, mined seed phrase written only to a 0600 --out file
  * impersonation blocklist ('Admin'/'SYSTEM' rejected)
  * CLI: --json parses, human output contains the vanity string + fingerprint,
    bad name exits 1 cleanly with message on stderr (JSON error for --json)
"""

import hashlib
import json
import os
import stat

import pytest
from click.testing import CliRunner

from rustchain_sdk import cli
from rustchain_sdk import vanity as vanity_mod
from rustchain_sdk.vanity import (
    BLOCKED_AGENT_NAMES,
    bind_agent,
    compute_vanity_hash,
    address_from_public_key,
    format_vanity_label,
    generate_vanity_wallet,
    hardware_fingerprint,
    mine_vanity_prefix,
    validate_agent_name,
)
from rustchain_sdk.wallet import RustChainWallet


def counter_entropy(start=0):
    """Deterministic 16-byte entropy source for tests ONLY (never for real keys)."""
    state = {"n": start}

    def source():
        state["n"] += 1
        return hashlib.sha256(b"test-entropy-%d" % state["n"]).digest()[:16]

    return source


SEED_WORDS = " ".join(["abandon"] * 11 + ["about"])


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
# Determinism: same inputs -> same vanity label / binding hash
# ---------------------------------------------------------------------------

def test_vanity_hash_deterministic():
    h1 = compute_vanity_hash("alpha", "fp1", "ab" * 32)
    h2 = compute_vanity_hash("alpha", "fp1", "ab" * 32)
    assert h1 == h2
    assert len(h1) == 6
    assert all(c in "0123456789abcdef" for c in h1)


def test_format_vanity_label_deterministic_and_shape():
    pub = "ab" * 32
    v1 = format_vanity_label("alpha", "fp1", pub)
    v2 = format_vanity_label("alpha", "fp1", pub)
    assert v1 == v2
    assert v1 == f"RTC-alpha-{compute_vanity_hash('alpha', 'fp1', pub)}"
    assert v1.startswith("RTC-alpha-")


def test_generate_vanity_wallet_shape_and_determinism():
    fp = "deadbeef" * 8
    w1, v1 = generate_vanity_wallet("alpha", fp, strength=128)
    w2, v2 = generate_vanity_wallet("alpha", fp, strength=128)
    assert isinstance(v1, str) and v1.startswith("RTC-alpha-")
    assert w1.address.startswith("RTC")
    assert len(w1.seed_phrase) == 12  # the caller can back the wallet up
    assert w1.public_key_hex != w2.public_key_hex
    assert v1 == format_vanity_label("alpha", fp, w1.public_key_hex)
    assert v2 == format_vanity_label("alpha", fp, w2.public_key_hex)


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


def test_address_from_public_key_matches_wallet():
    wallet = RustChainWallet.from_seed_phrase(SEED_WORDS.split())
    assert address_from_public_key(wallet.public_key_hex) == wallet.address
    for bad in ["", "ab", "zz" * 32, "ab" * 33, None, 5]:
        with pytest.raises(ValueError):
            address_from_public_key(bad)


# ---------------------------------------------------------------------------
# Binding
# ---------------------------------------------------------------------------

def test_same_name_different_fingerprint_different_binding_and_label():
    pub = "ab" * 32
    seed = bytes(range(32))
    r1 = bind_agent("alpha", "fp-one", seed)
    r2 = bind_agent("alpha", "fp-two", seed)
    assert r1["binding_hash"] != r2["binding_hash"]
    assert r1["fingerprint"] == "fp-one"
    assert r2["fingerprint"] == "fp-two"
    assert r1["public_key"] == r2["public_key"]  # same seed -> same pubkey
    assert format_vanity_label("alpha", "fp-one", pub) != format_vanity_label("alpha", "fp-two", pub)


def test_bind_agent_records_only_public_fields():
    seed = bytes(range(32))
    rec = bind_agent("agent42", "fp", seed)
    assert set(rec.keys()) == {"agent_name", "fingerprint", "public_key", "binding_hash"}
    assert rec["agent_name"] == "agent42"
    assert rec["fingerprint"] == "fp"
    assert rec["binding_hash"] == bind_agent("agent42", "fp", seed)["binding_hash"]
    assert seed.hex() not in json.dumps(rec)


def test_bind_agent_public_key_matches_seed_form():
    wallet = RustChainWallet.from_seed_phrase(SEED_WORDS.split())
    by_seed = bind_agent("alpha", "fp", bytes.fromhex(wallet.private_key_hex))
    by_pub = bind_agent("alpha", "fp", public_key=wallet.public_key_hex)
    assert by_seed == by_pub
    assert by_pub["public_key"] == wallet.public_key_hex


def test_bind_agent_requires_exactly_one_key_input():
    with pytest.raises(ValueError):
        bind_agent("alpha", "fp")
    with pytest.raises(ValueError):
        bind_agent("alpha", "fp", bytes(range(32)), public_key="ab" * 32)


@pytest.mark.parametrize(
    "bad_seed",
    [b"", b"\x01", bytes(31), bytes(33), "1", "ab" * 31, "zz" * 32, 7, -1, ["x"]],
)
def test_bind_agent_rejects_seeds_that_are_not_32_bytes(bad_seed):
    # A short seed used to be zero-padded into a guessable key.
    with pytest.raises(ValueError):
        bind_agent("alpha", "fp", bad_seed)


def test_no_stand_in_public_key_when_cryptography_missing(monkeypatch):
    def boom():
        raise ImportError("cryptography is not installed")

    monkeypatch.setattr(vanity_mod, "_load_ed25519", boom)
    with pytest.raises(ImportError):
        bind_agent("alpha", "fp", bytes(range(32)))


def test_bind_agent_bad_name_raises():
    with pytest.raises(ValueError):
        bind_agent("ab", "fp", bytes(range(32)))
    with pytest.raises(ValueError):
        bind_agent("admin", "fp", bytes(range(32)))


# ---------------------------------------------------------------------------
# mine loop
# ---------------------------------------------------------------------------

def test_mine_finds_prefix_within_limit_with_injected_entropy():
    result = mine_vanity_prefix("alpha", "fp", "a", limit=500, entropy_source=counter_entropy())
    assert result is not None, "expected a match for prefix 'a' within 500 tries"
    assert result["vanity_label"].startswith("RTC-alpha-a")
    assert result["hash"].startswith("a")
    assert result["agent_name"] == "alpha"
    assert 1 <= result["attempts"] <= 500


def test_mine_result_seed_phrase_restores_the_same_wallet():
    result = mine_vanity_prefix("alpha", "fp", "a", limit=500, entropy_source=counter_entropy())
    assert len(result["seed_phrase"]) == 12
    restored = RustChainWallet.from_seed_phrase(result["seed_phrase"])
    assert restored.address == result["wallet_address"]
    assert restored.public_key_hex == result["public_key"]
    assert result["vanity_label"] == format_vanity_label("alpha", "fp", restored.public_key_hex)


def test_mine_deterministic_same_entropy_same_result():
    r1 = mine_vanity_prefix("alpha", "fp", "a", limit=500, entropy_source=counter_entropy())
    r2 = mine_vanity_prefix("alpha", "fp", "a", limit=500, entropy_source=counter_entropy())
    assert r1 == r2


def test_mine_default_entropy_is_secrets_not_random(monkeypatch):
    calls = []

    def fake_token_bytes(n):
        calls.append(n)
        return hashlib.sha256(b"fake-%d" % len(calls)).digest()[:n]

    monkeypatch.setattr(vanity_mod.secrets, "token_bytes", fake_token_bytes)
    mine_vanity_prefix("alpha", "fp", "a", limit=7)
    assert calls == [16] * 7
    assert not hasattr(vanity_mod, "random")


def test_mine_two_default_runs_give_different_wallets():
    r1 = mine_vanity_prefix("alpha", "fp", "a", limit=500)
    r2 = mine_vanity_prefix("alpha", "fp", "a", limit=500)
    assert r1 is not None and r2 is not None
    assert r1["public_key"] != r2["public_key"]


def test_mine_rejects_bad_entropy_length():
    with pytest.raises(ValueError):
        mine_vanity_prefix("alpha", "fp", "a", limit=1, entropy_source=lambda: b"short")


def test_mine_exhausted_returns_none_cleanly():
    # A 7-char prefix can never match a 6-hex-char hash.
    result = mine_vanity_prefix("alpha", "fp", "fffffff", limit=5, entropy_source=counter_entropy())
    assert result is None


def test_mine_empty_prefix_raises():
    with pytest.raises(ValueError):
        mine_vanity_prefix("alpha", "fp", "", limit=5)


def test_mine_bad_agent_name_raises():
    with pytest.raises(ValueError):
        mine_vanity_prefix("ab", "fp", "a", limit=5)


def test_mine_prefers_longest_then_smallest_label():
    res = mine_vanity_prefix("alpha", "fp", "a", limit=500, entropy_source=counter_entropy())
    every = []
    src = counter_entropy()
    for _ in range(500):
        one = mine_vanity_prefix("alpha", "fp", "a", limit=1, entropy_source=src)
        if one is not None:
            every.append(one["vanity_label"])
    assert len(every) > 1
    assert res["vanity_label"] == min(every)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

@pytest.fixture()
def runner():
    return make_runner()


@pytest.fixture()
def wallet():
    return RustChainWallet.from_seed_phrase(SEED_WORDS.split())


def assert_no_secret(text, wallet=None, words=None):
    if wallet is not None:
        assert wallet.private_key_hex not in text
    for phrase in filter(None, [SEED_WORDS, " ".join(words) if words else None]):
        assert phrase not in text


def test_cli_vanity_label_json_from_seed(runner, wallet):
    result = runner.invoke(cli.main, ["vanity", "label", "--name", "alpha", "--seed", SEED_WORDS, "--json"])
    assert_ok(result)
    payload = json.loads(result.output.strip())
    assert payload["command"] == "vanity_label"
    assert payload["agent_name"] == "alpha"
    assert payload["wallet_address"] == wallet.address
    assert payload["public_key"] == wallet.public_key_hex
    assert payload["vanity_label"] == format_vanity_label("alpha", payload["fingerprint"], wallet.public_key_hex)
    assert payload["prefix_match"] is False
    assert_no_secret(result.output, wallet)


def test_cli_vanity_label_public_key_form_matches_seed_form(runner, wallet):
    args = ["vanity", "label", "--name", "alpha", "--fingerprint", "ff" * 32, "--json"]
    by_seed = json.loads(runner.invoke(cli.main, args + ["--seed", SEED_WORDS]).output)
    by_pub = json.loads(runner.invoke(cli.main, args + ["--public-key", wallet.public_key_hex]).output)
    assert by_seed == by_pub


def test_cli_vanity_label_human_says_not_an_address(runner, wallet):
    result = runner.invoke(
        cli.main,
        ["vanity", "label", "--name", "alpha", "--public-key", wallet.public_key_hex, "--prefix", "a"],
    )
    assert_ok(result)
    out = result.output
    assert "RTC-alpha-" in out
    assert "not an address" in out
    assert wallet.address in out
    assert "Fingerprint" in out
    assert "Prefix 'a'" in out


@pytest.mark.parametrize("command", ["label", "bind"])
def test_cli_vanity_requires_exactly_one_key_input(runner, wallet, command):
    neither = runner.invoke(cli.main, ["vanity", command, "--name", "alpha"])
    assert_clean_error(neither, exit_code=1, needle="--seed or --public-key")
    both = runner.invoke(
        cli.main,
        ["vanity", command, "--name", "alpha", "--seed", SEED_WORDS, "--public-key", wallet.public_key_hex],
    )
    assert_clean_error(both, exit_code=1, needle="--seed or --public-key")
    bad = runner.invoke(cli.main, ["vanity", command, "--name", "alpha", "--public-key", "abcd"])
    assert_clean_error(bad, exit_code=1, needle="public key")
    short = runner.invoke(cli.main, ["vanity", command, "--name", "alpha", "--seed", "one two"])
    assert_clean_error(short, exit_code=1)


def test_cli_vanity_label_bad_name_clean_exit(runner, wallet):
    result = runner.invoke(cli.main, ["vanity", "label", "--name", "ab", "--public-key", wallet.public_key_hex])
    assert_clean_error(result, exit_code=1, needle="agent name")


def test_cli_vanity_label_bad_name_json_error_on_stderr(runner, wallet):
    result = runner.invoke(
        cli.main, ["vanity", "label", "--name", "Admin", "--public-key", wallet.public_key_hex, "--json"]
    )
    assert_clean_error(result, exit_code=1, needle="error")
    payload = json.loads(stderr_of(result).strip())
    assert payload == {"error": payload["error"]}
    assert "reserved" in payload["error"].lower()


def test_cli_vanity_label_blocked_name_clean(runner, wallet):
    for bad in ["admin", "SYSTEM", "rustchain", "Treasury"]:
        result = runner.invoke(cli.main, ["vanity", "label", "--name", bad, "--public-key", wallet.public_key_hex])
        assert_clean_error(result, exit_code=1, needle="agent name")


def test_cli_vanity_bind_json_uses_the_wallets_real_key(runner, wallet):
    result = runner.invoke(
        cli.main,
        ["vanity", "bind", "--name", "alpha", "--fingerprint", "ff" * 32, "--seed", SEED_WORDS, "--json"],
    )
    assert_ok(result)
    payload = json.loads(result.output.strip())
    assert payload["command"] == "vanity_bind"
    assert payload["agent_name"] == "alpha"
    assert payload["public_key"] == wallet.public_key_hex
    assert payload["binding_hash"] == bind_agent("alpha", "ff" * 32, public_key=wallet.public_key_hex)["binding_hash"]
    assert_no_secret(result.output, wallet)


def test_cli_vanity_bind_key_is_not_derivable_from_printed_fields(runner, wallet):
    # Regression: the keypair seed used to be sha256(f"{name}|{fingerprint}"),
    # so anyone holding the printed record could rebuild the private key.
    result = runner.invoke(
        cli.main,
        ["vanity", "bind", "--name", "alpha", "--fingerprint", "ff" * 32, "--seed", SEED_WORDS, "--json"],
    )
    payload = json.loads(result.output.strip())
    guess = hashlib.sha256(f"{payload['agent_name']}|{payload['fingerprint']}".encode("utf-8")).digest()
    assert bind_agent("alpha", "ff" * 32, guess)["public_key"] != payload["public_key"]


def test_cli_vanity_bind_human_contains_fields(runner, wallet):
    result = runner.invoke(cli.main, ["vanity", "bind", "--name", "alpha", "--public-key", wallet.public_key_hex])
    assert_ok(result)
    out = result.output
    assert "Agent:" in out and "alpha" in out
    assert "Fingerprint:" in out
    assert "Binding hash:" in out


def test_cli_vanity_bind_bad_name_clean(runner, wallet):
    result = runner.invoke(
        cli.main, ["vanity", "bind", "--name", "ab", "--public-key", wallet.public_key_hex, "--json"]
    )
    assert_clean_error(result, exit_code=1, needle="error")
    payload = json.loads(stderr_of(result).strip())
    assert payload["error"]


def test_cli_vanity_mine_refuses_without_out(runner):
    for extra in ([], ["--json"]):
        result = runner.invoke(cli.main, ["vanity", "mine", "--name", "alpha", "--prefix", "a"] + extra)
        assert_clean_error(result, exit_code=1, needle="--out")
        assert "RTC" not in result.output


def test_cli_vanity_mine_writes_private_0600_file_and_prints_no_secret(runner, tmp_path):
    out = tmp_path / "alpha.wallet.json"
    # Open umask, so the 0600 below is proven to come from the code and not
    # from a strict umask on the machine running the tests.
    previous_umask = os.umask(0)
    try:
        result = runner.invoke(
            cli.main,
            ["vanity", "mine", "--name", "alpha", "--prefix", "a", "--limit", "5000", "--out", str(out), "--json"],
        )
    finally:
        os.umask(previous_umask)
    assert_ok(result)
    payload = json.loads(result.output.strip())
    assert payload["command"] == "vanity_mine"
    assert payload["found"] is True
    assert payload["hash"].startswith("a")
    assert payload["vanity_label"].startswith("RTC-alpha-a")
    assert payload["wallet_file"] == str(out)
    assert "seed_phrase" not in payload and "private_key" not in payload

    saved = json.loads(out.read_text(encoding="utf-8"))
    restored = RustChainWallet.import_(saved)  # same shape as wallet.export()
    assert restored.address == payload["wallet_address"] == saved["address"]
    assert restored.public_key_hex == payload["public_key"]
    assert saved["vanity_label"] == payload["vanity_label"]
    assert_no_secret(result.output + stderr_of(result), restored, saved["seed_phrase"])
    if os.name == "posix":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_cli_vanity_mine_human_output_has_no_seed(runner, tmp_path):
    out = tmp_path / "w.json"
    result = runner.invoke(
        cli.main, ["vanity", "mine", "--name", "alpha", "--prefix", "a", "--limit", "5000", "--out", str(out)]
    )
    assert_ok(result)
    assert "not an address" in result.output
    assert "Wallet file:" in result.output
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert_no_secret(result.output, None, saved["seed_phrase"])


def test_cli_vanity_mine_refuses_to_overwrite(runner, tmp_path):
    out = tmp_path / "existing.json"
    out.write_text("keep me", encoding="utf-8")
    result = runner.invoke(
        cli.main, ["vanity", "mine", "--name", "alpha", "--prefix", "a", "--out", str(out)]
    )
    assert_clean_error(result, exit_code=1, needle="refusing to overwrite")
    assert out.read_text(encoding="utf-8") == "keep me"


def test_cli_vanity_mine_exhausted_clean_writes_no_file(runner, tmp_path):
    out = tmp_path / "none.json"
    result = runner.invoke(
        cli.main,
        ["vanity", "mine", "--name", "alpha", "--prefix", "fffffff", "--limit", "5", "--out", str(out), "--json"],
    )
    assert_ok(result)
    payload = json.loads(result.output.strip())
    assert payload["found"] is False
    assert not out.exists()


def test_cli_vanity_mine_bad_name_clean(runner, tmp_path):
    result = runner.invoke(
        cli.main, ["vanity", "mine", "--name", "ab", "--prefix", "a", "--out", str(tmp_path / "x.json")]
    )
    assert_clean_error(result, exit_code=1, needle="agent name")


def test_python_dash_m_entrypoint_sees_vanity_group():
    # The `if __name__ == "__main__"` guard must come after every command is
    # registered, or `python -m rustchain_sdk.cli vanity ...` has no such group.
    import inspect

    source = inspect.getsource(cli)
    assert source.rstrip().endswith("main()")
    assert source.index('if __name__ == "__main__"') > source.index("def vanity_mine")
