#!/usr/bin/env python3
"""pytest suite for the RIP-302 agent-economy reference client (tools/rip302_demo_client.py).

Covers the documented end-to-end in-process flow:
  * quote -> signed-transfer payload (integer micro-RTC) -> receipt verify
  * the x402 replay rule: the same receipt submitted twice is rejected with an
    explicit error dict and NO POST to the node
  * the 402 payment-required path (explicit error dict, receipt NOT marked spent)
  * the malformed-receipt path (explicit error dicts, no POST)
  * the money rule: amounts are integer micro-RTC, and the client file contains
    no float numeric literals anywhere a money value could hide

Run from the repo root: ``python -m pytest tests/test_rip302_demo_client.py -q``
"""

from __future__ import annotations

import os
import re
import sys

# Bootstrap: the module under test lives under repo-root tools/.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from sdk.python.rustchain_sdk.wallet import RustChainWallet  # noqa: E402

from tools.rip302_demo_client import (  # noqa: E402
    Rip302DemoClient,
    MockTransport,
    advertise_capability,
    build_signed_transfer,
    canonical_receipt_message,
    issue_receipt,
    micro_rtc_to_rtc_str,
    request_quote,
    to_micro_rtc,
    verify_receipt,
)

CLIENT_FILE = os.path.join(_ROOT, "tools", "rip302_demo_client.py")


def _fresh_client(transport=None, chain_id="rustchain-mainnet-v2"):
    transport = transport or MockTransport()
    payer = RustChainWallet.create()
    return Rip302DemoClient(transport, payer, chain_id=chain_id), transport, payer


def _fresh_flow(client, receipt_id="rcpt_test_0001"):
    counterparty = RustChainWallet.create()
    advertisement = client.advertise("research", "agent research task", 250000, "https://50.28.86.131/agent/jobs")
    quote = client.quote(advertisement, counterparty.address, nonce=1001)
    payload = client.build_transfer(quote)
    receipt = client.issue_receipt(quote, payload, receipt_id=receipt_id)
    return quote, payload, receipt, counterparty


def _malformed_client_and_receipt():
    client, transport, _payer = _fresh_client()
    quote, payload, receipt, counterparty = _fresh_flow(client, receipt_id="rcpt_malformed_0001")
    return client, transport, quote, receipt


# --------------------------------------------------------------------------- #
# Happy path: quote -> sign -> receipt verify (money stays integer micro-RTC)
# --------------------------------------------------------------------------- #
def test_quote_sign_receipt_verify_happy_path():
    client, transport, _payer = _fresh_client()
    quote, payload, receipt, counterparty = _fresh_flow(client)

    assert isinstance(quote["price_micro_rtc"], int) and not isinstance(quote["price_micro_rtc"], bool)
    assert quote["price_micro_rtc"] == 250000
    assert isinstance(payload["amount_i64"], int) and payload["amount_i64"] == 250000
    assert isinstance(receipt["amount_i64"], int) and not isinstance(receipt["amount_i64"], bool)
    assert receipt["amount_i64"] == 250000
    assert receipt["payer"] == quote["payer"] == client.payer_wallet.address
    assert receipt["recipient"] == counterparty.address

    ok, err = verify_receipt(receipt, quote)
    assert ok is True
    assert err == {}

    # verify is pure: it must never POST, even on success.
    assert len(transport.posts) == 0


def test_micro_rtc_string_roundtrip_is_exact():
    assert micro_rtc_to_rtc_str(250000) == "0.25"
    assert micro_rtc_to_rtc_str(1000000) == "1"
    assert micro_rtc_to_rtc_str(0) == "0"
    assert to_micro_rtc(micro_rtc_to_rtc_str(250000), "amount") == 250000


# --------------------------------------------------------------------------- #
# x402 replay rule: same receipt twice -> explicit reject, NO POST
# --------------------------------------------------------------------------- #
def test_same_receipt_used_twice_rejected_client_side_no_post():
    client, transport, _payer = _fresh_client()
    quote, payload, receipt, _counterparty = _fresh_flow(client, receipt_id="rcpt_replay_0001")

    first = client.submit_payment(quote, receipt)
    assert first.get("ok") is True
    assert len(transport.posts) == 1

    replay = client.submit_payment(quote, receipt)
    assert replay.get("ok") is False
    assert replay.get("code") == "REPLAY"
    assert replay.get("receipt_id") == "rcpt_replay_0001"
    assert "already spent" in replay.get("error", "")
    # The hard rule: a replayed receipt must NOT produce a second POST.
    assert len(transport.posts) == 1

    # Spending a *different* receipt for the same quote still works (the ledger
    # keys on receipt_id, not quote_id).
    other = client.issue_receipt(quote, payload, receipt_id="rcpt_replay_0002")
    second = client.submit_payment(quote, other)
    assert second.get("ok") is True
    assert len(transport.posts) == 2


def test_replay_error_dict_is_explicit_and_no_post_even_when_transport_would_402():
    """A replayed receipt is rejected before the transport is ever consulted."""
    transport = MockTransport()
    client, _t, _payer = _fresh_client(transport)
    quote, _payload, receipt, _counterparty = _fresh_flow(client, receipt_id="rcpt_replay_402")

    transport.set_response("/wallet/transfer/signed", {"ok": True, "tx_hash": "mock_tx_prime"})
    first = client.submit_payment(quote, receipt)
    assert first.get("ok") is True
    assert len(transport.posts) == 1

    transport.set_402("/wallet/transfer/signed")
    replay = client.submit_payment(quote, receipt)
    assert replay.get("ok") is False
    assert replay.get("code") == "REPLAY"
    # No POST was issued for the replay despite the transport being armed to 402.
    assert len(transport.posts) == 1


# --------------------------------------------------------------------------- #
# 402 path (payment required) -> explicit error dict, receipt NOT spent
# --------------------------------------------------------------------------- #
def test_402_path_returns_explicit_error_and_receipt_not_spent():
    transport = MockTransport()
    transport.set_402("/wallet/transfer/signed")
    client, _t, _payer = _fresh_client(transport)
    quote, _payload, receipt, _counterparty = _fresh_flow(client, receipt_id="rcpt_402_0001")

    result = client.submit_payment(quote, receipt)
    assert result.get("ok") is False
    assert result.get("code") == "PAYMENT_REQUIRED"
    assert result.get("status") == 402
    assert "payment required" in str(result.get("error", "")).lower()
    # The receipt was NOT marked spent, so the payer can retry after funding.
    assert "rcpt_402_0001" not in client.spent_receipts

    # Retrying with funding restored succeeds (proves the 402 did not strand it).
    transport.set_response("/wallet/transfer/signed", {"ok": True, "tx_hash": "mock_tx_funded"})
    retry = client.submit_payment(quote, receipt)
    assert retry.get("ok") is True
    assert "rcpt_402_0001" in client.spent_receipts


def test_transport_generic_error_is_explicit_and_not_spent():
    transport = MockTransport()
    transport.set_response("/wallet/transfer/signed", {"ok": False, "error": "node unreachable"})
    client, _t, _payer = _fresh_client(transport)
    quote, _payload, receipt, _counterparty = _fresh_flow(client, receipt_id="rcpt_err_0001")

    result = client.submit_payment(quote, receipt)
    assert result.get("ok") is False
    assert result.get("code") == "TRANSPORT_ERROR"
    assert "rcpt_err_0001" not in client.spent_receipts


# --------------------------------------------------------------------------- #
# Malformed receipt path -> explicit error dicts, no POST
# --------------------------------------------------------------------------- #
def test_malformed_receipt_missing_fields_no_post():
    client, transport, quote, receipt = _malformed_client_and_receipt()
    broken = dict(receipt)
    broken.pop("receipt_sig")
    ok, err = verify_receipt(broken, quote)
    assert ok is False
    assert err.get("code") == "MALFORMED_RECEIPT"
    assert len(transport.posts) == 0

    submit = client.submit_payment(quote, broken)
    assert submit.get("ok") is False
    assert submit.get("code") == "MALFORMED_RECEIPT"
    assert len(transport.posts) == 0


def test_malformed_receipt_float_amount_rejected_no_post():
    client, transport, quote, receipt = _malformed_client_and_receipt()
    broken = dict(receipt)
    broken["amount_i64"] = 250000.0  # float, not integer micro-RTC
    ok, err = verify_receipt(broken, quote)
    assert ok is False
    assert err.get("code") == "AMOUNT_MUST_BE_INTEGER_MICRO_RTC"
    assert len(transport.posts) == 0

    submit = client.submit_payment(quote, broken)
    assert submit.get("ok") is False
    assert submit.get("code") == "AMOUNT_MUST_BE_INTEGER_MICRO_RTC"
    assert len(transport.posts) == 0


def test_malformed_receipt_bad_receipt_signature_no_post():
    client, transport, quote, receipt = _malformed_client_and_receipt()
    broken = dict(receipt)
    broken["receipt_sig"] = "deadbeef" * 8  # wrong signature
    ok, err = verify_receipt(broken, quote)
    assert ok is False
    assert err.get("code") == "INVALID_RECEIPT_SIGNATURE"
    assert len(transport.posts) == 0


def test_malformed_receipt_bad_transfer_signature_no_post():
    client, transport, quote, receipt = _malformed_client_and_receipt()
    broken = dict(receipt)
    broken["transfer_sig"] = "cafebabe" * 8  # wrong transfer signature
    ok, err = verify_receipt(broken, quote)
    assert ok is False
    assert err.get("code") == "INVALID_TRANSFER_SIGNATURE"
    assert len(transport.posts) == 0


def test_malformed_receipt_wrong_quote_mismatch_no_post():
    client, transport, quote, receipt = _malformed_client_and_receipt()
    other_quote = dict(quote)
    other_quote["quote_id"] = "quote_other"
    ok, err = verify_receipt(receipt, other_quote)
    assert ok is False
    assert err.get("code") == "QUOTE_MISMATCH"
    assert len(transport.posts) == 0


def test_malformed_receipt_not_a_dict():
    ok, err = verify_receipt(None, {"quote_id": "q", "payer": "p", "recipient": "r", "price_micro_rtc": 1})
    assert ok is False
    assert err.get("code") == "MALFORMED_RECEIPT"


def test_advertise_rejects_float_price():
    payer = RustChainWallet.create().address
    try:
        advertise_capability(payer, "research", "task", 250000.0, "https://50.28.86.131/agent/jobs")
    except TypeError:
        pass
    else:
        raise AssertionError("advertise_capability must reject a float price_micro_rtc")


def test_quote_copies_int_price():
    payer = RustChainWallet.create().address
    recipient = RustChainWallet.create().address
    advertisement = advertise_capability(payer, "research", "task", 300000, "https://50.28.86.131/agent/jobs")
    quote = request_quote(advertisement, payer, recipient, nonce=7)
    assert isinstance(quote["price_micro_rtc"], int)
    assert quote["price_micro_rtc"] == 300000


# --------------------------------------------------------------------------- #
# Money rule: no float numeric literals in the client file
# --------------------------------------------------------------------------- #
def test_client_file_has_no_float_literal_on_money():
    with open(CLIENT_FILE, "r", encoding="utf-8") as handle:
        text = handle.read()
    # Strip IPv4 address tokens (e.g. the node host 50.28.86.131) so a dotted
    # quad is not mistaken for a float money literal.
    without_ips = re.sub(r"\d+\.\d+\.\d+\.\d+", "", text)
    floats = re.findall(r"\d+\.\d+", without_ips)
    assert floats == [], f"float numeric literals present in client file (money must be int micro-RTC): {floats}"
    # And the file never calls float( on an amount.
    assert "float(" not in text


def test_amounts_stay_int_through_full_flow():
    client, transport, _payer = _fresh_client()
    quote, payload, receipt, _counterparty = _fresh_flow(client, receipt_id="rcpt_intflow_0001")
    for label, value in (
        ("quote price", quote["price_micro_rtc"]),
        ("payload amount_i64", payload["amount_i64"]),
        ("receipt amount_i64", receipt["amount_i64"]),
        ("receipt fee_i64", receipt["fee_i64"]),
    ):
        assert isinstance(value, int) and not isinstance(value, bool), f"{label} is not an int micro-RTC: {value!r}"
    result = client.submit_payment(quote, receipt)
    assert result.get("ok") is True
    assert isinstance(result.get("amount_i64"), int)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(0)
