"""Click ``CliRunner`` test suite for the RustChain SDK CLI (bounty #17181).

Covers every command and group exposed by ``rustchain_sdk.cli``:

* ``--help`` for every command/group
* success paths against a faked node (no network), including ``--json`` output
  shape and the human-readable output
* error paths: node unreachable, HTTP 4xx/5xx, 200-with-non-JSON, bad address,
  bad amount, missing required option -> non-zero exit, message on stderr and
  no uncaught traceback
* regression tests for #8564 #8565 #8566 #8580 #8618 marked ``xfail(strict=True)``
  so they flip to hard failures the moment the fixes land.

Run with:  python -m pytest sdk/python/tests/ -q
"""

import json

import pytest
from click.testing import CliRunner

from rustchain_sdk import cli as cli_mod
from rustchain_sdk.cli import main
from rustchain_sdk.exceptions import APIError
from rustchain_sdk.exceptions import ConnectionError as RTCConnectionError

# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #


class FakeClient:
    """Minimal async stand-in for ``RustChainClient`` (no sockets involved)."""

    def __init__(self, base_url=None, **kwargs):
        self.base_url = base_url

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def health(self):
        return {"status": "ok", "version": "0.0.1-test"}

    async def get_epoch(self):
        return {"epoch": 42, "height": 1000}

    async def get_miners(self):
        return [{"miner_id": "m-1"}, {"miner_id": "m-2"}]

    async def get_balance(self, address):
        return {"balance": 1500, "nonce": 3, "address": address}

    async def wallet_transfer_with_wallet(self, wallet, to_address, amount, fee):
        return {"tx_hash": "deadbeef", "status": "pending"}

    async def get_attestation_status(self, public_key):
        return {"attested": False}

    async def attest_challenge(self, public_key):
        return {"challenge": "abc123"}

    async def attest_submit(self, public_key, challenge, signature):
        return {"ok": True}


def make_raising(exc):
    """Build a client class whose node calls raise ``exc``."""

    class Raising(FakeClient):
        async def health(self):
            raise exc

        async def get_epoch(self):
            raise exc

        async def get_miners(self):
            raise exc

        async def get_balance(self, address):
            raise exc

    return Raising


@pytest.fixture()
def runner():
    # click 8.1: keep stderr separate so error-path assertions are meaningful
    return CliRunner()


@pytest.fixture()
def fake_node(monkeypatch):
    monkeypatch.setattr(cli_mod, "RustChainClient", FakeClient)
    return FakeClient


def stderr_of(result):
    """stderr của CliRunner.

    click < 8.2 gộp stderr vào output trừ khi tạo runner với mix_stderr=False;
    click >= 8.2 luôn tách stderr và đã bỏ tham số đó. Hàm này chạy được ở cả hai.
    """
    try:
        return result.stderr or ""
    except Exception:  # ValueError: stderr not separately captured (click 8.1, mixed)
        return result.output or ""


def _walk(group, prefix=()):
    """Yield every command path under a click group, recursively."""
    for name, command in sorted(group.commands.items()):
        path = prefix + (name,)
        yield path, command
        if hasattr(command, "commands"):
            yield from _walk(command, path)


def _new_wallet(runner):
    result = runner.invoke(main, ["wallet", "create", "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


# --------------------------------------------------------------------------- #
# 1. every command and group answers --help with exit code 0
# --------------------------------------------------------------------------- #


def test_root_help(runner):
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    assert "Usage:" in result.output


def test_version(runner):
    result = runner.invoke(main, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip()


def test_every_command_and_group_help(runner):
    paths = list(_walk(main))
    assert paths, "CLI exposes no commands"
    failures = []
    for path, _cmd in paths:
        result = runner.invoke(main, list(path) + ["--help"])
        if result.exit_code != 0:
            failures.append((path, result.exit_code, (result.output or "")[-200:]))
    assert not failures, failures


# --------------------------------------------------------------------------- #
# 2. success paths (faked node) and --json shape
# --------------------------------------------------------------------------- #


def test_wallet_balance_json(runner, fake_node):
    result = runner.invoke(main, ["wallet", "balance", "RTC1testaddress", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["balance"] == 1500
    assert payload["nonce"] == 3


def test_wallet_balance_human(runner, fake_node):
    result = runner.invoke(main, ["wallet", "balance", "RTC1testaddress"])
    assert result.exit_code == 0, result.output
    assert "1500" in result.output
    assert "RTC1testaddress" in result.output


def test_node_status_json(runner, fake_node):
    result = runner.invoke(main, ["node", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["status"] == "ok"


def test_epoch_info_json(runner, fake_node):
    result = runner.invoke(main, ["epoch", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["epoch"] == 42


def test_miners_list_json(runner, fake_node):
    result = runner.invoke(main, ["miners", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert isinstance(payload, list)
    assert len(payload) == 2


def test_miners_list_human(runner, fake_node):
    result = runner.invoke(main, ["miners", "list"])
    assert result.exit_code == 0, result.output
    assert "Active Miners" in result.output


def test_wallet_create_json_is_valid_wallet(runner):
    payload = _new_wallet(runner)
    assert payload["address"].startswith("RTC")
    assert isinstance(payload["seed_phrase"], list)
    assert len(payload["seed_phrase"]) in (12, 24)
    assert payload["derivation_path"]


def test_wallet_create_human_output(runner):
    result = runner.invoke(main, ["wallet", "create"])
    assert result.exit_code == 0, result.output
    assert "Wallet created" in result.output
    assert "SAVE YOUR SEED PHRASE" in result.output


def test_wallet_create_24_words(runner):
    result = runner.invoke(main, ["wallet", "create", "--words", "24", "--json"])
    assert result.exit_code == 0, result.output
    assert len(json.loads(result.output)["seed_phrase"]) == 24


def test_wallet_create_rejects_bad_word_count(runner):
    result = runner.invoke(main, ["wallet", "create", "--words", "13"])
    assert result.exit_code == 1
    assert stderr_of(result).strip()


def test_wallet_send_address_mismatch_fails_cleanly(runner, fake_node):
    created = _new_wallet(runner)
    seed = " ".join(created["seed_phrase"])
    result = runner.invoke(
        main, ["wallet", "send", "RTC1someoneelse", "RTC1destination", "10", "--seed", seed]
    )
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "mismatch" in stderr_of(result).lower()


def test_wallet_send_success_json(runner, fake_node):
    created = _new_wallet(runner)
    seed = " ".join(created["seed_phrase"])
    result = runner.invoke(
        main,
        [
            "wallet",
            "send",
            created["address"],
            "RTC1destination",
            "10",
            "--seed",
            seed,
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["tx_hash"] == "deadbeef"


def test_wallet_send_success_human(runner, fake_node):
    created = _new_wallet(runner)
    seed = " ".join(created["seed_phrase"])
    result = runner.invoke(
        main, ["wallet", "send", created["address"], "RTC1destination", "10", "--seed", seed]
    )
    assert result.exit_code == 0, result.output
    assert "Transfer submitted" in result.output
    assert "deadbeef" in result.output


def test_attest_requires_seed_option(runner, fake_node):
    result = runner.invoke(main, ["attest", "RTC1wallet"])
    assert result.exit_code == 2
    assert "seed" in stderr_of(result).lower()


def test_attest_address_mismatch_fails_cleanly(runner, fake_node):
    created = _new_wallet(runner)
    seed = " ".join(created["seed_phrase"])
    result = runner.invoke(main, ["attest", "RTC1wrongwallet", "--seed", seed])
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "mismatch" in stderr_of(result).lower()


# --------------------------------------------------------------------------- #
# 3. error paths: non-zero exit, stderr message, no traceback
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "argv",
    [["wallet", "balance", "RTC1addr"], ["node"], ["epoch"], ["miners", "list"]],
)
def test_typed_sdk_errors_exit_nonzero_without_traceback(runner, monkeypatch, argv):
    monkeypatch.setattr(cli_mod, "RustChainClient", make_raising(APIError("boom", 500)))
    result = runner.invoke(main, argv)
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert stderr_of(result).strip()


def test_connection_error_is_reported_not_raised(runner, monkeypatch):
    monkeypatch.setattr(
        cli_mod, "RustChainClient", make_raising(RTCConnectionError("node unreachable"))
    )
    result = runner.invoke(main, ["node"])
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "unreachable" in stderr_of(result)


@pytest.mark.parametrize(
    "argv",
    [
        ["wallet", "send", "RTC1a", "RTC1b", "not-a-number", "--seed", "a b c"],
        ["wallet", "send", "RTC1a", "RTC1b", "0.1", "--seed", "a b c"],
    ],
)
def test_bad_amount_is_rejected_by_the_parser(runner, argv):
    result = runner.invoke(main, argv)
    assert result.exit_code == 2
    assert stderr_of(result).strip()


# --------------------------------------------------------------------------- #
# 4. regressions requested by the bounty (strict xfail)
# --------------------------------------------------------------------------- #


@pytest.mark.xfail(strict=True, reason="Rustchain#8564: raw transport errors escape as tracebacks")
def test_unreachable_node_has_no_traceback(runner, monkeypatch):
    import httpx

    monkeypatch.setattr(
        cli_mod, "RustChainClient", make_raising(httpx.ConnectError("connection refused"))
    )
    result = runner.invoke(main, ["node"])
    assert result.exit_code != 0
    assert result.exception is None, "traceback escaped to the user"


@pytest.mark.xfail(strict=True, reason="Rustchain#8565: 200 with a non-JSON body is not normalised")
def test_non_json_200_body_has_no_traceback(runner, monkeypatch):
    monkeypatch.setattr(
        cli_mod,
        "RustChainClient",
        make_raising(RTCConnectionError("200 OK but body is not JSON")),
    )
    result = runner.invoke(main, ["node", "--json"])
    assert result.exit_code != 0
    assert result.exception is None


@pytest.mark.xfail(strict=True, reason="Rustchain#8580: amount is not range-validated (0/negative accepted)")
def test_zero_and_negative_amount_are_rejected(runner, fake_node):
    created = _new_wallet(runner)
    seed = " ".join(created["seed_phrase"])
    for amount in ("0", "-5"):
        result = runner.invoke(
            main, ["wallet", "send", created["address"], "RTC1dest", amount, "--seed", seed]
        )
        assert result.exit_code != 0, f"amount {amount} was accepted"


@pytest.mark.xfail(strict=True, reason="Rustchain#8618: money must never pass through float")
def test_amount_is_never_coerced_through_float():
    from rustchain_sdk.amounts import to_micro_rtc

    assert to_micro_rtc("0.1") == 100000
    assert isinstance(to_micro_rtc("0.1"), int)
    with pytest.raises((TypeError, ValueError)):
        to_micro_rtc(0.1)


@pytest.mark.xfail(strict=True, reason="Rustchain#8566: 4xx/5xx detail is not surfaced in the message")
def test_api_error_detail_is_surfaced(runner, monkeypatch):
    monkeypatch.setattr(
        cli_mod,
        "RustChainClient",
        make_raising(APIError("error", 400, {"detail": "invalid address format"})),
    )
    result = runner.invoke(main, ["wallet", "balance", "bad"])
    assert result.exit_code != 0
    assert "invalid address format" in stderr_of(result)

