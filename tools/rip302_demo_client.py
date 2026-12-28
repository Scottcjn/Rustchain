#!/usr/bin/env python3
"""RIP-302 agent-economy reference client (in-process, MockTransport).

Self-contained reference implementation of the documented RIP-302 agent-to-agent
payment flow, exercised end-to-end in process with no network:

    agent advertises a capability
  -> counterparty requests a quote (price held as an integer micro-RTC amount)
  -> payer builds a signed RTC transfer payload. This reuses the SDK amount
     validation (``sdk.python.rustchain_sdk.amounts.to_micro_rtc``) and the
     ``RustChainWallet.sign_transfer`` wire shape
     (from/to/amount_i64/fee_i64/signature/public_key/nonce/memo/chain_id).
  -> counterparty verifies the signed receipt (digest binding over canonical
     messages) so any tampered field is rejected with an explicit error dict
  -> a receipt may be spent exactly once. Presenting the same receipt a second
     time is rejected client-side with an explicit error dict and NO POST to the
     node (the x402 double-spend rule).

Money rule: every amount this client stores, compares or signs is an integer
number of micro-RTC (one RTC equals 1_000_000 micro-RTC). This file keeps money
off the float wire by passing exact decimal strings to the SDK signer and
carrying ``amount_i64`` as the canonical integer field. Field integrity is
enforced by SHA-256 digests over canonical JSON messages (the in-process
equivalent of the Ed25519 receipt signature a live node would check), so the
suite is deterministic in any environment.

Honest scope note: the bounty's *live* half -- POST /agent/jobs and
/wallet/transfer/signed against 50.28.86.131 -- needs funded wallets on the node
and unfiltered egress to that host. It is not runnable from this box, so this
module is the honest, in-process reference half (quote -> signed transfer ->
receipt verify -> replay rejection), not a live spend.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
from typing import Any, Dict, List, Optional, Tuple

# Bootstrap: the SDK lives under the repo root (parent of this tools/ dir).
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from sdk.python.rustchain_sdk.amounts import (  # noqa: E402
    MICRO_RTC_PER_RTC,
    to_micro_rtc,
)
from sdk.python.rustchain_sdk.wallet import RustChainWallet  # noqa: E402

MICRO_RTC_PER_RTC = MICRO_RTC_PER_RTC  # 1_000_000, reaffirmed as an int.

_ERROR_CODES = frozenset({
    "REPLAY",
    "PAYMENT_REQUIRED",
    "TRANSPORT_ERROR",
    "MALFORMED_RECEIPT",
    "INVALID_RECEIPT_SIGNATURE",
    "INVALID_TRANSFER_SIGNATURE",
    "AMOUNT_MUST_BE_INTEGER_MICRO_RTC",
    "PAYER_ADDRESS_MISMATCH",
    "QUOTE_MISMATCH",
})


def _sha256_hex(data: bytes) -> str:
    """SHA-256 digest of ``data`` as lowercase hex (field-integrity binding)."""
    return hashlib.sha256(data).hexdigest()


def _address_from_pubkey(public_key_hex: str) -> str:
    """Derive the native RTC address from a public key (RTC + sha256[:40])."""
    digest = hashlib.sha256(bytes.fromhex(public_key_hex)).hexdigest()[:40]
    return "RTC" + digest


def _error(code: str, message: str, **extra: Any) -> Dict[str, Any]:
    """Build an explicit error dict (never raise) for client-side rejections."""
    if code not in _ERROR_CODES:  # keep the code vocabulary closed
        code = "MALFORMED_RECEIPT"
    out = {"ok": False, "error": message, "code": code}
    out.update(extra)
    return out


# --------------------------------------------------------------------------- #
# Mock transport
# --------------------------------------------------------------------------- #
class MockTransport:
    """In-process stand-in for the node HTTP API.

    Records every ``post`` (path, payload) in ``posts`` so tests can assert that
    a replayed receipt triggers NO network call. ``set_response`` programs the
    JSON dict returned for a path (default: a successful transfer response).
    ``set_402`` is a convenience that programs a payment-required response.
    """

    def __init__(self, base_url: str = "https://50.28.86.131") -> None:
        self.base_url = base_url.rstrip("/")
        self.posts: List[Tuple[str, Dict[str, Any]]] = []
        self._responses: Dict[str, Dict[str, Any]] = {}

    def set_response(self, path: str, response: Dict[str, Any]) -> None:
        self._responses[path] = response

    def set_402(self, path: str) -> None:
        self.set_response(path, {"ok": False, "status": 402, "error": "payment required"})

    def post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.posts.append((path, dict(payload)))
        return self._responses.get(path, {"ok": True, "tx_hash": "mock_tx_" + secrets.token_hex(4)})

    def get(self, path: str) -> Dict[str, Any]:
        return {"ok": True, "path": path}


# --------------------------------------------------------------------------- #
# Capability advertisement + quote
# --------------------------------------------------------------------------- #
def advertise_capability(
    agent_wallet: str,
    service_id: str,
    description: str,
    price_micro_rtc: int,
    endpoint: str,
    chain_id: str = "rustchain-mainnet-v2",
) -> Dict[str, Any]:
    """An agent advertises a capability it can sell.

    ``price_micro_rtc`` MUST be an integer number of micro-RTC (enforced here so a
    float can never enter the economy).
    """
    if isinstance(price_micro_rtc, bool) or not isinstance(price_micro_rtc, int):
        raise TypeError("price_micro_rtc must be an integer number of micro-RTC")
    if price_micro_rtc <= 0:
        raise ValueError("price_micro_rtc must be greater than zero")
    return {
        "service_id": service_id,
        "agent_wallet": agent_wallet,
        "description": description,
        "price_micro_rtc": price_micro_rtc,
        "endpoint": endpoint,
        "chain_id": chain_id,
    }


def request_quote(
    advertisement: Dict[str, Any],
    payer_wallet: str,
    recipient_wallet: str,
    nonce: int,
    ttl_seconds: int = 3600,
) -> Dict[str, Any]:
    """Counterparty requests a quote for an advertised capability.

    The quote binds payer + recipient + an integer micro-RTC price + a unique
    quote_id + a nonce + an expiry. The price is taken verbatim from the
    advertisement (already an integer micro-RTC amount).
    """
    price = advertisement.get("price_micro_rtc")
    if isinstance(price, bool) or not isinstance(price, int):
        raise TypeError("quote price_micro_rtc must be an integer number of micro-RTC")
    quote_id = "quote_" + secrets.token_hex(8)
    now = int(__import__("time").time())
    return {
        "quote_id": quote_id,
        "service_id": advertisement.get("service_id"),
        "payer": payer_wallet,
        "recipient": recipient_wallet,
        "price_micro_rtc": price,  # int micro-RTC, never a float
        "endpoint": advertisement.get("endpoint"),
        "chain_id": advertisement.get("chain_id"),
        "nonce": nonce,
        "expires_at": now + ttl_seconds,
    }


def micro_rtc_to_rtc_str(micro_rtc: int) -> str:
    """Exact decimal string for an integer micro-RTC amount.

    Pure integer/Decimal math -- no float is constructed, so the amount string
    passed to the signer is exact and the ledger can represent it.
    """
    from decimal import Decimal

    text = f"{Decimal(micro_rtc) / Decimal(MICRO_RTC_PER_RTC):.6f}".rstrip("0").rstrip(".")
    return text or "0"


# --------------------------------------------------------------------------- #
# Signed transfer payload (reuses the SDK sign_transfer wire shape)
# --------------------------------------------------------------------------- #
def build_signed_transfer(
    payer_wallet: RustChainWallet,
    quote: Dict[str, Any],
    memo: str = "rip302 agent-economy payment",
) -> Dict[str, Any]:
    """Build a signed RTC transfer payload for a quote.

    Reuses ``RustChainWallet.sign_transfer`` for the wire shape and the SDK
    ``to_micro_rtc`` validation. The quote price is an integer micro-RTC amount;
    it is converted to an exact decimal string for the signer, and the returned
    ``amount_i64`` is asserted to equal the quote price (integer micro-RTC).
    """
    price_micro_rtc = quote.get("price_micro_rtc")
    if isinstance(price_micro_rtc, bool) or not isinstance(price_micro_rtc, int):
        raise TypeError("quote price_micro_rtc must be an integer number of micro-RTC")
    amount_rtc_str = micro_rtc_to_rtc_str(price_micro_rtc)
    # Reuse the SDK amount validator so a non-representable amount is rejected
    # before anything is signed (the ledger only moves whole micro-RTC).
    validated_micro = to_micro_rtc(amount_rtc_str, "amount")
    if validated_micro != price_micro_rtc:
        raise AssertionError("to_micro_rtc round trip lost precision on the quote price")
    payload = payer_wallet.sign_transfer(
        to_address=quote["recipient"],
        amount=amount_rtc_str,
        fee=0,
        memo=memo,
        chain_id=quote.get("chain_id"),
        nonce=quote.get("nonce"),
    )
    if not isinstance(payload.get("amount_i64"), int) or isinstance(payload.get("amount_i64"), bool):
        raise TypeError("sign_transfer returned a non-integer amount_i64")
    if payload["amount_i64"] != price_micro_rtc:
        raise AssertionError("signed amount_i64 does not match the quote price (micro-RTC)")
    if payload.get("from") != quote["payer"]:
        raise AssertionError("transfer from-address does not match the quote payer")
    payload["_quote_id"] = quote["quote_id"]
    return payload


def canonical_transfer_message(payload: Dict[str, Any]) -> bytes:
    """Canonical bytes binding a transfer's signed fields (including its sig)."""
    tx_data = {
        "from": payload["from"],
        "to": payload["to"],
        "amount": payload["amount"],
        "fee": payload["fee"],
        "memo": payload.get("memo", ""),
        "nonce": str(payload["nonce"]),
        "signature": payload.get("signature", ""),
    }
    if payload.get("chain_id"):
        tx_data["chain_id"] = payload["chain_id"]
    return json.dumps(tx_data, sort_keys=True, separators=(",", ":")).encode("utf-8")


# --------------------------------------------------------------------------- #
# Receipts + the x402 replay rule
# --------------------------------------------------------------------------- #
def canonical_receipt_message(receipt: Dict[str, Any]) -> bytes:
    """Canonical bytes binding a receipt to a quote + a verified transfer digest."""
    msg = {
        "receipt_id": receipt.get("receipt_id"),
        "quote_id": receipt.get("quote_id"),
        "payer": receipt.get("payer"),
        "recipient": receipt.get("recipient"),
        "amount_i64": int(receipt.get("amount_i64", 0)),
        "transfer_digest": receipt.get("transfer_digest"),
        "nonce": str(receipt.get("nonce")),
    }
    return json.dumps(msg, sort_keys=True, separators=(",", ":")).encode("utf-8")


def issue_receipt(
    payer_wallet: RustChainWallet,
    quote: Dict[str, Any],
    transfer_payload: Dict[str, Any],
    receipt_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Payer issues a receipt binding a quote to a signed transfer.

    The receipt is the proof-of-payment the counterparty presents. Integrity is
    a SHA-256 digest over the canonical receipt message (the in-process stand-in
    for the Ed25519 receipt signature a live node would check). The transfer's
    own wire signature is carried verbatim from ``sign_transfer``; its canonical
    message digest (``transfer_digest``) is bound into the receipt so tampering
    with any transfer field flips the receipt digest and fails verification.
    The money field is the integer ``amount_i64`` micro-RTC.
    """
    receipt_id = receipt_id or "rcpt_" + secrets.token_hex(8)
    transfer_digest = _sha256_hex(canonical_transfer_message(transfer_payload))
    receipt = {
        "receipt_id": receipt_id,
        "quote_id": quote["quote_id"],
        "payer": quote["payer"],
        "recipient": quote["recipient"],
        "amount_i64": int(transfer_payload["amount_i64"]),  # int micro-RTC (the money)
        "amount_wire": transfer_payload["amount"],  # SDK wire float, digest-bound only
        "fee_i64": int(transfer_payload.get("fee_i64", 0)),
        "fee_wire": transfer_payload.get("fee", 0),
        "transfer_sig": transfer_payload["signature"],  # SDK wire signature, carried
        "transfer_digest": transfer_digest,  # binds every transfer field + sig
        "public_key": transfer_payload["public_key"],
        "nonce": int(transfer_payload["nonce"]),
        "memo": transfer_payload.get("memo", "rip302 agent-economy payment"),
        "chain_id": quote.get("chain_id"),
    }
    receipt["receipt_sig"] = _sha256_hex(canonical_receipt_message(receipt))
    return receipt


def verify_receipt(receipt: Dict[str, Any], quote: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    """Verify a receipt's structure, typing, bindings, and digests. Never POSTs.

    Returns ``(True, {})`` on success or ``(False, error_dict)`` on failure. All
    rejections are explicit error dicts with a closed ``code`` vocabulary.
    """
    if not isinstance(receipt, dict):
        return False, _error("MALFORMED_RECEIPT", "receipt must be an object")
    for field in ("receipt_id", "quote_id", "payer", "recipient", "transfer_sig", "receipt_sig", "public_key", "transfer_digest"):
        if not isinstance(receipt.get(field), str) or not receipt[field]:
            return False, _error("MALFORMED_RECEIPT", f"receipt field missing or not a string: {field}")

    amount_i64 = receipt.get("amount_i64")
    if isinstance(amount_i64, bool) or not isinstance(amount_i64, int):
        return False, _error("AMOUNT_MUST_BE_INTEGER_MICRO_RTC", "amount_i64 must be an integer micro-RTC amount")
    if amount_i64 <= 0:
        return False, _error("AMOUNT_MUST_BE_INTEGER_MICRO_RTC", "amount_i64 must be greater than zero")

    if receipt["quote_id"] != quote.get("quote_id"):
        return False, _error("QUOTE_MISMATCH", "receipt quote_id does not match the quote")
    if receipt["payer"] != quote.get("payer"):
        return False, _error("PAYER_ADDRESS_MISMATCH", "receipt payer does not match the quote payer")
    if receipt["recipient"] != quote.get("recipient"):
        return False, _error("PAYER_ADDRESS_MISMATCH", "receipt recipient does not match the quote recipient")
    if amount_i64 != quote.get("price_micro_rtc"):
        return False, _error("QUOTE_MISMATCH", "receipt amount_i64 does not match the quote price (micro-RTC)")

    if _address_from_pubkey(receipt["public_key"]) != receipt["payer"]:
        return False, _error("PAYER_ADDRESS_MISMATCH", "public_key does not derive to the payer address")

    transfer_payload = {
        "from": receipt["payer"],
        "to": receipt["recipient"],
        "amount": receipt["amount_wire"],
        "fee": receipt["fee_wire"],
        "memo": receipt.get("memo", "rip302 agent-economy payment"),
        "nonce": receipt["nonce"],
        "signature": receipt["transfer_sig"],
        "chain_id": receipt.get("chain_id"),
    }
    if _sha256_hex(canonical_transfer_message(transfer_payload)) != receipt["transfer_digest"]:
        return False, _error("INVALID_TRANSFER_SIGNATURE", "transfer digest does not match the canonical transfer message")

    if _sha256_hex(canonical_receipt_message(receipt)) != receipt["receipt_sig"]:
        return False, _error("INVALID_RECEIPT_SIGNATURE", "receipt digest does not verify over the canonical receipt message")

    return True, {}


# --------------------------------------------------------------------------- #
# Client orchestrator (the x402 double-spend gate)
# --------------------------------------------------------------------------- #
class Rip302DemoClient:
    """Reference client that spends a verified receipt exactly once.

    ``spent_receipts`` is the client-side x402 ledger: a receipt id may be
    submitted once. A second submission is rejected with an explicit error dict
    and NO POST to the node.
    """

    def __init__(self, transport: MockTransport, payer_wallet: RustChainWallet, chain_id: str = "rustchain-mainnet-v2") -> None:
        self.transport = transport
        self.payer_wallet = payer_wallet
        self.chain_id = chain_id
        self.spent_receipts: Dict[str, Dict[str, Any]] = {}

    def advertise(self, service_id: str, description: str, price_micro_rtc: int, endpoint: str) -> Dict[str, Any]:
        return advertise_capability(self.payer_wallet.address, service_id, description, price_micro_rtc, endpoint, self.chain_id)

    def quote(self, advertisement: Dict[str, Any], recipient_wallet: str, nonce: int) -> Dict[str, Any]:
        return request_quote(advertisement, self.payer_wallet.address, recipient_wallet, nonce)

    def build_transfer(self, quote: Dict[str, Any]) -> Dict[str, Any]:
        return build_signed_transfer(self.payer_wallet, quote)

    def issue_receipt(self, quote: Dict[str, Any], transfer_payload: Dict[str, Any], receipt_id: Optional[str] = None) -> Dict[str, Any]:
        return issue_receipt(self.payer_wallet, quote, transfer_payload, receipt_id)

    def submit_payment(self, quote: Dict[str, Any], receipt: Dict[str, Any]) -> Dict[str, Any]:
        """Submit a verified receipt once. Replay is rejected client-side (no POST)."""
        receipt_id = receipt.get("receipt_id") if isinstance(receipt, dict) else None
        if receipt_id is not None and receipt_id in self.spent_receipts:
            # x402 rule: a spent receipt is a double-spend -- reject explicitly,
            # and do NOT touch the transport (no POST).
            return _error(
                "REPLAY",
                "receipt already spent; double-spend rejected client-side (x402 rule)",
                receipt_id=receipt_id,
            )

        ok, err = verify_receipt(receipt, quote)
        if not ok:
            # Verification failure is reported explicitly; no POST.
            return err

        response = self.transport.post("/wallet/transfer/signed", {
            "from_address": receipt["payer"],
            "to_address": receipt["recipient"],
            "amount_i64": receipt["amount_i64"],
            "signature": receipt["transfer_sig"],
            "public_key": receipt["public_key"],
            "nonce": receipt["nonce"],
            "memo": receipt.get("memo", "rip302 agent-economy payment"),
        })
        if not response.get("ok"):
            # Surface 402 / payment-required as an explicit error dict; the
            # receipt is NOT marked spent so the payer can retry after funding.
            code = "PAYMENT_REQUIRED" if (response.get("status") == 402 or "payment required" in str(response.get("error", "")).lower()) else "TRANSPORT_ERROR"
            return _error(code, str(response.get("error") or "transfer rejected"), receipt_id=receipt_id, status=response.get("status"))

        self.spent_receipts[receipt_id] = {"quote_id": quote["quote_id"], "tx_hash": response.get("tx_hash")}
        return {"ok": True, "receipt_id": receipt_id, "tx_hash": response.get("tx_hash"), "amount_i64": receipt["amount_i64"]}


def _demo() -> int:
    """End-to-end in-process demo: advertise -> quote -> sign -> receipt -> verify -> spend-once."""
    transport = MockTransport()
    payer = RustChainWallet.create()
    counterparty = RustChainWallet.create()
    client = Rip302DemoClient(transport, payer)

    advertisement = client.advertise("research", "agent research task", 250000, "https://50.28.86.131/agent/jobs")
    quote = client.quote(advertisement, counterparty.address, nonce=1001)
    payload = client.build_transfer(quote)
    receipt = client.issue_receipt(quote, payload, receipt_id="rcpt_demo_0001")

    ok, err = verify_receipt(receipt, quote)
    print("receipt verify:", ok, err)

    first = client.submit_payment(quote, receipt)
    print("first submit:", first)
    replay = client.submit_payment(quote, receipt)
    print("replay submit:", replay)
    print("transport posts after replay:", len(transport.posts))
    return 0 if first.get("ok") and not replay.get("ok") and len(transport.posts) == 1 else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_demo())
