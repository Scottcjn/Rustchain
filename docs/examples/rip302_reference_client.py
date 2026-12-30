#!/usr/bin/env python3
"""RIP-302 agent-economy reference example (in-process only, mock transport).

This is an EXAMPLE, not an integration. Nothing in this file talks to a node:
every "POST" goes to ``MockTransport``, an in-memory stand-in. It shows the
shape of an agent-to-agent payment and the checks each side should make:

    seller advertises a capability
  -> payer requests a quote (price held as an integer micro-RTC amount)
  -> payer builds a signed RTC transfer payload with the SDK
     (``RustChainWallet.sign_transfer``; amounts validated by
     ``rustchain_sdk.amounts.to_micro_rtc``)
  -> seller issues a receipt and signs it with its own Ed25519 wallet key
  -> payer verifies the receipt: the seller's Ed25519 signature, that the
     seller's public key hashes to the recipient address in the quote, and the
     payer's Ed25519 signature on the transfer itself
  -> a receipt is submitted at most once per ledger (see "Replay" below)

Signatures: both proofs are real Ed25519 signatures made with
``RustChainWallet.sign`` and checked with the ``cryptography`` package. The
SHA-256 values in a receipt (``transfer_digest``, ``receipt_digest``) are
identifiers only. A digest proves nothing about who wrote a receipt, because
anyone can recompute it after changing a field; verification never relies on
one.

Replay: the client keeps a ledger of spent receipt ids. By default it lives in
memory; pass ``ledger_path`` to keep it in a JSON file so a restart, or a
second client using the same file, still refuses a spent receipt. This is a
client-side courtesy check. It cannot stop a different client, or one with a
different ledger file, from presenting the same receipt, so the node must
enforce single use itself. Node-side enforcement is not part of this example.

Money rule: every amount stored, compared or signed here is an integer number
of micro-RTC (one RTC equals 1_000_000 micro-RTC).

Not covered: the live RIP-302 job API (``/agent/jobs`` and friends) and a real
``/wallet/transfer/signed`` call. Those need funded wallets on a node and have
not been run for this example.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

# Bootstrap: the SDK lives under the repo root (two levels above docs/examples/).
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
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
    "SELLER_ADDRESS_MISMATCH",
    "QUOTE_MISMATCH",
})


def _sha256_hex(data: bytes) -> str:
    """SHA-256 digest of ``data`` as lowercase hex (field-integrity binding)."""
    return hashlib.sha256(data).hexdigest()


def _address_from_pubkey(public_key_hex: str) -> str:
    """Derive the native RTC address from a public key (RTC + sha256[:40])."""
    digest = hashlib.sha256(bytes.fromhex(public_key_hex)).hexdigest()[:40]
    return "RTC" + digest


def _verify_ed25519(public_key_hex: str, signature_hex: str, message: bytes) -> bool:
    """True only if ``signature_hex`` is a valid Ed25519 signature over ``message``.

    Uses the ``cryptography`` package (the same library the SDK wallet signs
    with). Any malformed key or signature is simply "not valid", never a crash.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
        public_key.verify(bytes.fromhex(signature_hex), message)
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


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
    """In-process stand-in for the node HTTP API. No request leaves the process.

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


def signed_transfer_message(payload: Dict[str, Any]) -> bytes:
    """The exact bytes ``RustChainWallet.sign_transfer`` signs for a transfer.

    Mirrors the SDK's canonical JSON (from/to/amount/fee/memo/nonce, plus
    chain_id when set) so the payer's wire signature can be checked here.
    """
    tx_data = {
        "from": payload["from"],
        "to": payload["to"],
        "amount": payload["amount"],
        "fee": payload["fee"],
        "memo": payload.get("memo", ""),
        "nonce": str(payload["nonce"]),
    }
    if payload.get("chain_id"):
        tx_data["chain_id"] = payload["chain_id"]
    return json.dumps(tx_data, sort_keys=True, separators=(",", ":")).encode("utf-8")


def canonical_transfer_message(payload: Dict[str, Any]) -> bytes:
    """Canonical bytes of a transfer including its signature (used for an id only)."""
    tx_data = json.loads(signed_transfer_message(payload).decode("utf-8"))
    tx_data["signature"] = payload.get("signature", "")
    return json.dumps(tx_data, sort_keys=True, separators=(",", ":")).encode("utf-8")


# --------------------------------------------------------------------------- #
# Receipts
# --------------------------------------------------------------------------- #
_RECEIPT_SIGNED_FIELDS = (
    "receipt_id",
    "quote_id",
    "payer",
    "recipient",
    "amount_i64",
    "amount_wire",
    "fee_i64",
    "fee_wire",
    "transfer_sig",
    "transfer_digest",
    "public_key",
    "seller_public_key",
    "nonce",
    "memo",
    "chain_id",
)


def canonical_receipt_message(receipt: Dict[str, Any]) -> bytes:
    """Canonical bytes the seller signs: every receipt field except the proofs.

    Covers all of ``_RECEIPT_SIGNED_FIELDS`` so no field of a receipt can be
    changed without invalidating the seller's signature.
    """
    msg = {field: receipt.get(field) for field in _RECEIPT_SIGNED_FIELDS}
    return json.dumps(msg, sort_keys=True, separators=(",", ":")).encode("utf-8")


def issue_receipt(
    seller_wallet: RustChainWallet,
    quote: Dict[str, Any],
    transfer_payload: Dict[str, Any],
    receipt_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Seller issues a receipt for a signed transfer and signs it with its key.

    ``seller_wallet`` must be the wallet of the quote's ``recipient``; a wallet
    for any other address is refused. ``receipt_sig`` is the seller's Ed25519
    signature (hex) over ``canonical_receipt_message``. ``receipt_digest`` and
    ``transfer_digest`` are SHA-256 identifiers and prove nothing by themselves.
    The money field is the integer ``amount_i64`` micro-RTC.
    """
    if seller_wallet.address != quote["recipient"]:
        raise ValueError("receipt must be issued by the quote recipient's wallet")
    receipt_id = receipt_id or "rcpt_" + secrets.token_hex(8)
    receipt = {
        "receipt_id": receipt_id,
        "quote_id": quote["quote_id"],
        "payer": quote["payer"],
        "recipient": quote["recipient"],
        "amount_i64": int(transfer_payload["amount_i64"]),  # int micro-RTC (the money)
        "amount_wire": transfer_payload["amount"],  # SDK wire value, as signed by the payer
        "fee_i64": int(transfer_payload.get("fee_i64", 0)),
        "fee_wire": transfer_payload.get("fee", 0),
        "transfer_sig": transfer_payload["signature"],  # payer's Ed25519 signature
        "transfer_digest": _sha256_hex(canonical_transfer_message(transfer_payload)),  # id only
        "public_key": transfer_payload["public_key"],  # payer's public key
        "seller_public_key": seller_wallet.public_key_hex,
        "nonce": int(transfer_payload["nonce"]),
        "memo": transfer_payload.get("memo", "rip302 agent-economy payment"),
        "chain_id": quote.get("chain_id"),
    }
    message = canonical_receipt_message(receipt)
    receipt["receipt_digest"] = _sha256_hex(message)  # id only, not a proof
    receipt["receipt_sig"] = seller_wallet.sign(message).hex()
    return receipt


def verify_receipt(receipt: Dict[str, Any], quote: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    """Verify a receipt's structure, bindings and both Ed25519 signatures. Never POSTs.

    Returns ``(True, {})`` on success or ``(False, error_dict)`` on failure. All
    rejections are explicit error dicts with a closed ``code`` vocabulary.
    """
    if not isinstance(receipt, dict):
        return False, _error("MALFORMED_RECEIPT", "receipt must be an object")
    for field in ("receipt_id", "quote_id", "payer", "recipient", "transfer_sig", "receipt_sig", "public_key", "seller_public_key", "transfer_digest"):
        if not isinstance(receipt.get(field), str) or not receipt[field]:
            return False, _error("MALFORMED_RECEIPT", f"receipt field missing or not a string: {field}")
    for field in ("amount_wire", "fee_wire", "nonce"):
        if field not in receipt:
            return False, _error("MALFORMED_RECEIPT", f"receipt field missing: {field}")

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

    try:
        payer_address = _address_from_pubkey(receipt["public_key"])
        seller_address = _address_from_pubkey(receipt["seller_public_key"])
    except ValueError:
        return False, _error("MALFORMED_RECEIPT", "receipt public key is not valid hex")
    if payer_address != receipt["payer"]:
        return False, _error("PAYER_ADDRESS_MISMATCH", "public_key does not derive to the payer address")
    # The seller's key must be the key behind the recipient address in the quote,
    # otherwise anyone could sign a receipt with a key of their own.
    if seller_address != quote.get("recipient"):
        return False, _error("SELLER_ADDRESS_MISMATCH", "seller_public_key does not derive to the quote recipient address")

    # Payer's Ed25519 signature over the transfer, and the signed amount must be
    # the integer amount the receipt claims.
    try:
        wire_micro = to_micro_rtc(receipt["amount_wire"], "amount")
    except Exception:
        return False, _error("INVALID_TRANSFER_SIGNATURE", "transfer amount on the wire is not a valid RTC amount")
    if wire_micro != amount_i64:
        return False, _error("INVALID_TRANSFER_SIGNATURE", "signed transfer amount does not equal amount_i64")
    transfer_payload = {
        "from": receipt["payer"],
        "to": receipt["recipient"],
        "amount": receipt["amount_wire"],
        "fee": receipt["fee_wire"],
        "memo": receipt.get("memo", "rip302 agent-economy payment"),
        "nonce": receipt["nonce"],
        "chain_id": receipt.get("chain_id"),
    }
    if not _verify_ed25519(receipt["public_key"], receipt["transfer_sig"], signed_transfer_message(transfer_payload)):
        return False, _error("INVALID_TRANSFER_SIGNATURE", "payer Ed25519 signature does not verify over the transfer")

    # Seller's Ed25519 signature over every receipt field.
    if not _verify_ed25519(receipt["seller_public_key"], receipt["receipt_sig"], canonical_receipt_message(receipt)):
        return False, _error("INVALID_RECEIPT_SIGNATURE", "seller Ed25519 signature does not verify over the receipt")

    return True, {}


# --------------------------------------------------------------------------- #
# Client (verify, then submit at most once per ledger)
# --------------------------------------------------------------------------- #
class SpentReceiptLedger:
    """Client-side record of spent receipt ids.

    In memory by default. With ``path`` the record is a JSON file that is
    re-read before every check and replaced atomically on every write, so a
    restarted client, or a second client given the same file, still refuses a
    spent receipt. It is not a lock: two processes racing on one receipt can
    both pass the check. Only the node can make single use a guarantee.
    """

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path
        self._entries: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError(f"spent-receipt ledger is not a JSON object: {self.path}")
        self._entries = data

    def __contains__(self, receipt_id: object) -> bool:
        self._load()
        return receipt_id in self._entries

    def __getitem__(self, receipt_id: str) -> Dict[str, Any]:
        self._load()
        return self._entries[receipt_id]

    def __len__(self) -> int:
        self._load()
        return len(self._entries)

    def mark_spent(self, receipt_id: str, record: Dict[str, Any]) -> None:
        self._load()
        self._entries[receipt_id] = record
        if not self.path:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        fd, tmp_path = tempfile.mkstemp(prefix=".spent-receipts-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._entries, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        except BaseException:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise


class Rip302ReferenceClient:
    """Example payer-side client that submits a verified receipt at most once.

    ``spent_receipts`` is the client-side ledger (see ``SpentReceiptLedger``).
    A receipt id already in it is rejected with an explicit error dict and NO
    POST. Pass ``ledger_path`` to keep the ledger in a file across restarts.
    The node still has to enforce single use; this check only saves a round
    trip for an honest client.
    """

    def __init__(
        self,
        transport: MockTransport,
        payer_wallet: RustChainWallet,
        chain_id: str = "rustchain-mainnet-v2",
        ledger_path: Optional[str] = None,
    ) -> None:
        self.transport = transport
        self.payer_wallet = payer_wallet
        self.chain_id = chain_id
        self.spent_receipts = SpentReceiptLedger(ledger_path)

    def advertise(self, service_id: str, description: str, price_micro_rtc: int, endpoint: str) -> Dict[str, Any]:
        return advertise_capability(self.payer_wallet.address, service_id, description, price_micro_rtc, endpoint, self.chain_id)

    def quote(self, advertisement: Dict[str, Any], recipient_wallet: str, nonce: int) -> Dict[str, Any]:
        return request_quote(advertisement, self.payer_wallet.address, recipient_wallet, nonce)

    def build_transfer(self, quote: Dict[str, Any]) -> Dict[str, Any]:
        return build_signed_transfer(self.payer_wallet, quote)


    def submit_payment(self, quote: Dict[str, Any], receipt: Dict[str, Any]) -> Dict[str, Any]:
        """Submit a verified receipt once. Replay is rejected client-side (no POST)."""
        receipt_id = receipt.get("receipt_id") if isinstance(receipt, dict) else None
        if receipt_id is not None and receipt_id in self.spent_receipts:
            # Already in this ledger: reject explicitly and do NOT touch the
            # transport (no POST). The node must enforce this too.
            return _error(
                "REPLAY",
                "receipt already spent; rejected client-side by the spent-receipt ledger",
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

        self.spent_receipts.mark_spent(receipt_id, {"quote_id": quote["quote_id"], "tx_hash": response.get("tx_hash")})
        return {"ok": True, "receipt_id": receipt_id, "tx_hash": response.get("tx_hash"), "amount_i64": receipt["amount_i64"]}


def _demo() -> int:
    """In-process walk-through against the mock transport (no node involved)."""
    transport = MockTransport()
    payer = RustChainWallet.create()
    seller = RustChainWallet.create()
    client = Rip302ReferenceClient(transport, payer)

    advertisement = client.advertise("research", "agent research task", 250000, "https://50.28.86.131/agent/jobs")
    quote = client.quote(advertisement, seller.address, nonce=1001)
    payload = client.build_transfer(quote)
    receipt = issue_receipt(seller, quote, payload, receipt_id="rcpt_demo_0001")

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
