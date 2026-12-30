# SPDX-License-Identifier: MIT
"""CLI tests for the bounty #39 keystore-file send flow.

Covers:
- ``wallet send <to> <amount> --keystore <file>`` (and the ``--from`` alias):
  keystore file flow sends successfully and echoes the exact amount.
- Missing keystore file -> clean exit 1 with a ``keystore`` message.
- Keystore address mismatch -> clean exit 1 with ``Address mismatch``.
- ``--seed`` still works (regression against the legacy signature).
- Neither ``--seed`` nor ``--keystore`` -> clean exit 1.
- The top-level ``send``/``balance``/``create`` aliases (``rustchain-wallet``
  is a console_script alias for the same ``cli.main`` entry point; the
  console_script name itself is setup.py-only and is not distinguishable via
  CliRunner, so it is not asserted here).

Transport is mocked with ``httpx.MockTransport`` behind the real
``RustChainClient``; wallet signing uses a fake wallet. No live network.
"""

import json
import os
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from rustchain_sdk import cli
from rustchain_sdk.client import RustChainClient as RealRustChainClient

NODE = "https://node.fixture.test"
FROM_ADDR = "RTC" + "a" * 40
TO_ADDR = "RTC" + "b" * 40
WRONG_ADDR = "RTC" + "c" * 40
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


def assert_ok(result):
    assert result.exit_code == 0, f"exit {result.exit_code}: {result.output}"
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output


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

    def factory(base_url=cli.DEFAULT_NODE_URL, **_kwargs):
        client = RealRustChainClient(base_url=base_url)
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
    }
    routes.update(overrides or {})
    return routes


def keystore_payload(address=FROM_ADDR, words=None):
    return {"seed_phrase": list(words) if words else list(SEED_WORDS), "address": address}


def write_keystore(tmp_path, payload):
    path = tmp_path / "keystore.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def send_args(*args, **kwargs):
    return ["wallet", "send"] + list(args)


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


# ---------------------------------------------------------------------------
# Keystore file flow
# ---------------------------------------------------------------------------
class TestKeystoreSend:
    def test_keystore_send_success(self, runner, monkeypatch, fake_wallet, tmp_path):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, keystore_payload())
        result = runner.invoke(
            cli.main,
            send_args(TO_ADDR, "1", "--keystore", keystore, "--node", NODE),
        )
        assert_ok(result)
        assert "Transfer submitted!" in result.output
        assert "To:       " + TO_ADDR in result.output
        assert "Amount:   1 RTC" in result.output
        assert "Fee:      0 RTC" in result.output

    def test_keystore_send_from_alias(self, runner, monkeypatch, fake_wallet, tmp_path):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, keystore_payload())
        result = runner.invoke(
            cli.main,
            send_args(TO_ADDR, "2.5", "--from", keystore, "--fee", "0.01", "--node", NODE),
        )
        assert_ok(result)
        assert "Amount:   2.5 RTC" in result.output
        assert "Fee:      0.01 RTC" in result.output

    def test_keystore_send_with_matching_from_address(
        self, runner, monkeypatch, fake_wallet, tmp_path
    ):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, keystore_payload())
        result = runner.invoke(
            cli.main,
            send_args(
                FROM_ADDR, TO_ADDR, "1", "--keystore", keystore, "--node", NODE
            ),
        )
        assert_ok(result)
        assert "Transfer submitted!" in result.output

    def test_keystore_send_seed_phrase_as_string(
        self, runner, monkeypatch, fake_wallet, tmp_path
    ):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(
            tmp_path, {"seed_phrase": SEED, "address": FROM_ADDR}
        )
        result = runner.invoke(
            cli.main,
            send_args(TO_ADDR, "1", "--keystore", keystore, "--node", NODE),
        )
        assert_ok(result)
        assert "Transfer submitted!" in result.output

    def test_keystore_send_top_level_alias(
        self, runner, monkeypatch, fake_wallet, tmp_path
    ):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, keystore_payload())
        result = runner.invoke(
            cli.main,
            ["send", TO_ADDR, "1", "--keystore", keystore, "--node", NODE],
        )
        assert_ok(result)
        assert "Transfer submitted!" in result.output
        assert "Amount:   1 RTC" in result.output

    def test_keystore_missing_file_exits_1(self, runner, monkeypatch, fake_wallet, tmp_path):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            send_args(TO_ADDR, "1", "--keystore", str(tmp_path / "nope.json"), "--node", NODE),
        )
        assert_clean_error(result, exit_code=1, needle="keystore")
        assert ("POST", "/wallet/transfer/signed") not in log.paths()

    def test_keystore_unreadable_is_clean_error(self, runner, monkeypatch, fake_wallet, tmp_path):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, keystore_payload())

        def _boom(*args, **kwargs):
            raise OSError("boom")

        monkeypatch.setattr("builtins.open", _boom)
        result = runner.invoke(
            cli.main,
            send_args(TO_ADDR, "1", "--keystore", keystore, "--node", NODE),
        )
        assert_clean_error(result, exit_code=1, needle="keystore")

    def test_keystore_invalid_json_exits_1(self, runner, monkeypatch, fake_wallet, tmp_path):
        install_transport(monkeypatch, ok_routes())
        path = tmp_path / "keystore.json"
        path.write_text("not json", encoding="utf-8")
        result = runner.invoke(
            cli.main,
            send_args(TO_ADDR, "1", "--keystore", str(path), "--node", NODE),
        )
        assert_clean_error(result, exit_code=1, needle="keystore")

    def test_keystore_bad_seed_phrase_exits_1(self, runner, monkeypatch, fake_wallet, tmp_path):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, {"seed_phrase": ["only", "three"], "address": FROM_ADDR})
        result = runner.invoke(
            cli.main,
            send_args(TO_ADDR, "1", "--keystore", keystore, "--node", NODE),
        )
        assert_clean_error(result, exit_code=1, needle="keystore")

    def test_keystore_missing_address_field_no_from(self, runner, monkeypatch, fake_wallet, tmp_path):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, {"seed_phrase": list(SEED_WORDS)})
        result = runner.invoke(
            cli.main,
            send_args(TO_ADDR, "1", "--keystore", keystore, "--node", NODE),
        )
        assert_clean_error(result, exit_code=1, needle="keystore")

    def test_keystore_address_mismatch_exits_1(self, runner, monkeypatch, fake_wallet, tmp_path):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, keystore_payload(address=WRONG_ADDR))
        result = runner.invoke(
            cli.main,
            send_args(FROM_ADDR, TO_ADDR, "1", "--keystore", keystore, "--node", NODE),
        )
        assert_clean_error(result, exit_code=1, needle="Address mismatch")
        assert "Traceback" not in (result.output + stderr_of(result))

    def test_no_seed_no_keystore_exits_1(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            send_args(TO_ADDR, "1", "--node", NODE),
        )
        assert_clean_error(result, exit_code=1)
        assert "Traceback" not in (result.output + stderr_of(result))


# ---------------------------------------------------------------------------
# Legacy --seed regression + top-level aliases
# ---------------------------------------------------------------------------
class TestSeedRegressionAndAliases:
    def test_seed_still_works(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            send_args(FROM_ADDR, TO_ADDR, "1", "--seed", SEED, "--node", NODE),
        )
        assert_ok(result)
        assert "Transfer submitted!" in result.output
        assert "Amount:   1 RTC" in result.output

    def test_seed_empty_still_clean_error(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            send_args(FROM_ADDR, TO_ADDR, "1", "--seed", "", "--node", NODE),
        )
        assert_clean_error(result, exit_code=1, needle="Seed phrase")

    def test_top_level_balance_alias(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["balance", FROM_ADDR, "--node", NODE])
        assert_ok(result)
        assert "Balance:  21 RTC" in result.output

    def test_top_level_create_alias(self, runner):
        result = runner.invoke(cli.main, ["create", "--words", "12", "--json"])
        assert_ok(result)
        payload = json.loads(result.output.strip())
        assert payload["address"].startswith("RTC")
        assert len(payload["seed_phrase"]) == 12

    def test_keystore_help_shows_from_alias(self, runner):
        result = runner.invoke(cli.main, ["wallet", "send", "--help"])
        assert_ok(result)
        help_text = " ".join(result.output.split())
        assert "--keystore" in help_text
        assert "--from" in help_text
        assert "exit 3" in help_text.lower() or "3 = result unknown" in help_text


# ---------------------------------------------------------------------------
# Plaintext keystore safety (review of #8821)
# ---------------------------------------------------------------------------
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX file modes only")


class TestKeystorePlaintextSafety:
    def test_keystore_and_from_together_is_rejected(
        self, runner, monkeypatch, fake_wallet, tmp_path
    ):
        log = install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, keystore_payload())
        other = tmp_path / "other.json"
        other.write_text(json.dumps(keystore_payload()), encoding="utf-8")
        result = runner.invoke(
            cli.main,
            send_args(TO_ADDR, "1", "--keystore", keystore, "--from", str(other), "--node", NODE),
        )
        assert_clean_error(result, exit_code=1, needle="not both")
        assert ("POST", "/wallet/transfer/signed") not in log.paths()

    def test_top_level_alias_rejects_both_flags(
        self, runner, monkeypatch, fake_wallet, tmp_path
    ):
        log = install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, keystore_payload())
        result = runner.invoke(
            cli.main,
            ["send", TO_ADDR, "1", "--from", keystore, "--keystore", keystore, "--node", NODE],
        )
        assert_clean_error(result, exit_code=1, needle="not both")
        assert ("POST", "/wallet/transfer/signed") not in log.paths()

    @posix_only
    def test_group_or_other_readable_keystore_warns_on_stderr(
        self, runner, monkeypatch, fake_wallet, tmp_path
    ):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, keystore_payload())
        os.chmod(keystore, 0o644)
        result = runner.invoke(
            cli.main, send_args(TO_ADDR, "1", "--keystore", keystore, "--node", NODE)
        )
        assert_ok(result)
        err = stderr_of(result)
        assert "not encrypted" in err
        assert "chmod 600" in err
        assert "644" in err

    @posix_only
    def test_private_keystore_does_not_warn(
        self, runner, monkeypatch, fake_wallet, tmp_path
    ):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, keystore_payload())
        os.chmod(keystore, 0o600)
        result = runner.invoke(
            cli.main, send_args(TO_ADDR, "1", "--keystore", keystore, "--node", NODE)
        )
        assert_ok(result)
        assert "not encrypted" not in (getattr(result, "stderr", "") or "")
        assert "not encrypted" not in result.output

    def test_help_says_keystore_is_not_encrypted(self, runner):
        for argv in (["wallet", "send", "--help"], ["send", "--help"]):
            result = runner.invoke(cli.main, argv)
            assert_ok(result)
            help_text = " ".join(result.output.split())
            assert "NOT encrypted" in help_text
            assert "plain text" in help_text

    def test_readme_says_keystore_is_not_encrypted(self):
        readme = Path(__file__).resolve().parents[1] / "README.md"
        text = " ".join(readme.read_text(encoding="utf-8").split())
        assert "keystore file is not encrypted" in text
        assert "chmod 600" in text

    def test_keystore_json_that_is_not_an_object_exits_1(
        self, runner, monkeypatch, fake_wallet, tmp_path
    ):
        install_transport(monkeypatch, ok_routes())
        keystore = write_keystore(tmp_path, ["not", "an", "object"])
        result = runner.invoke(
            cli.main, send_args(TO_ADDR, "1", "--keystore", keystore, "--node", NODE)
        )
        assert_clean_error(result, exit_code=1, needle="keystore")
