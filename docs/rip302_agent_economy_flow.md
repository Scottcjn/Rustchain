# RIP-302 agent payment flow (reference example, mock only)

This document describes the example in
[`docs/examples/rip302_reference_client.py`](examples/rip302_reference_client.py),
exercised by [`tests/test_rip302_reference_client.py`](../tests/test_rip302_reference_client.py).

**It is an example, not an integration.** Every request goes to an in-memory
`MockTransport`; nothing here has been run against a node. See
[What this example does not do](#what-this-example-does-not-do).

## Money rule

- 1 RTC = 1_000_000 micro-RTC.
- Every amount the client stores, compares, or signs is an **integer** number of
  micro-RTC (`amount_i64`). The module contains **no float numeric literals** —
  the only decimal strings are exact `micro_rtc_to_rtc_str` renderings handed to
  the SDK signer, and `to_micro_rtc` (SDK) re-validates them before signing.
- The SDK `sign_transfer` wire payload carries a float `amount`/`fee` for
  backwards-compatible node message rebuilds; the canonical money field is the
  integer `amount_i64`.

## Sequence

```mermaid
sequenceDiagram
    autonumber
    participant A as Payer agent (wallet)
    participant C as Seller (quote recipient, wallet)
    participant R as rip302_reference_client (in-process)
    participant T as MockTransport (in memory, no node)

    A->>R: advertise_capability(service, price_micro_rtc:int)
    R-->>A: advertisement {service_id, agent_wallet, price_micro_rtc, endpoint, chain_id}
    C->>R: request_quote(advertisement, payer, recipient, nonce)
    R-->>C: quote {quote_id, payer, recipient, price_micro_rtc:int, nonce, expires_at}
    A->>R: build_signed_transfer(quote) -> sign_transfer wire payload
    R-->>A: payload {from, to, amount_i64:int, fee_i64:int, signature, public_key, nonce, memo, chain_id}
    C->>R: issue_receipt(seller_wallet, quote, payload) -> receipt signed with the seller's Ed25519 key
    A->>R: verify_receipt(receipt, quote)
    R-->>A: (True, {}) -- checks both Ed25519 signatures, never POSTs
    A->>R: submit_payment(quote, receipt)
    R->>T: POST /wallet/transfer/signed to the mock (only if receipt_id unspent)
    alt receipt_id already in the spent-receipt ledger
        R-->>A: {ok:False, code:"REPLAY", receipt_id} -- NO POST
    else mock returns 402 payment required
        R-->>A: {ok:False, code:"PAYMENT_REQUIRED", status:402} -- receipt NOT marked spent (retryable)
    else mock returns generic error
        R-->>A: {ok:False, code:"TRANSPORT_ERROR"} -- receipt NOT marked spent
    else mock accepts
        R->>R: spent_receipts.mark_spent(receipt_id, {quote_id, tx_hash})
        R-->>A: {ok:True, receipt_id, tx_hash, amount_i64}
    end
```

## Field reference

### Capability advertisement
| Field | Type | Meaning |
|---|---|---|
| `service_id` | str | capability the agent sells (e.g. `research`) |
| `agent_wallet` | str | RTC address of the advertising agent |
| `description` | str | human-readable capability description |
| `price_micro_rtc` | **int** | price in integer micro-RTC (float rejected with `TypeError`) |
| `endpoint` | str | where the capability is served (e.g. `https://50.28.86.131/agent/jobs`) |
| `chain_id` | str | network binding for the signed transfer |

### Quote
| Field | Type | Meaning |
|---|---|---|
| `quote_id` | str | unique quote identifier |
| `service_id` | str | advertised capability |
| `payer` / `recipient` | str | RTC addresses bound to the payment |
| `price_micro_rtc` | **int** | integer micro-RTC price, copied verbatim from the ad |
| `endpoint` / `chain_id` | str | carried from the advertisement |
| `nonce` | int | single-use nonce bound into the signed transfer |
| `expires_at` | int | unix seconds after which the quote is stale |

### Signed transfer payload (reuses `RustChainWallet.sign_transfer` wire shape)
| Field | Type | Meaning |
|---|---|---|
| `from` / `to` | str | payer / recipient RTC addresses |
| `amount` | float | SDK wire encoding (digest-bound only) |
| `amount_i64` | **int** | canonical integer micro-RTC amount (== quote price, asserted) |
| `fee_i64` | int | integer micro-RTC fee (0 in the example) |
| `signature` | str | Ed25519 signature over the canonical transfer message |
| `public_key` | str | payer public key (derives to `from`) |
| `nonce` | int | the quote nonce, carried as `str(nonce)` in the signed message |
| `memo` / `chain_id` | str | memo + network binding |

### Receipt (seller-signed acknowledgement of a signed transfer)
| Field | Type | Meaning |
|---|---|---|
| `receipt_id` | str | unique receipt identifier (the replay-ledger key) |
| `quote_id` | str | binds the receipt to one quote |
| `payer` / `recipient` | str | RTC addresses (must match the quote) |
| `amount_i64` | **int** | integer micro-RTC amount (must equal quote `price_micro_rtc`) |
| `amount_wire` / `fee_wire` | float | SDK wire values exactly as the payer signed them |
| `transfer_sig` | str | payer's Ed25519 signature from `sign_transfer` |
| `public_key` | str | payer public key (must hash to `payer`) |
| `seller_public_key` | str | seller public key (must hash to the quote `recipient`) |
| `receipt_sig` | str | seller's Ed25519 signature over every field above plus `nonce`, `memo`, `chain_id` and `transfer_digest` |
| `transfer_digest` / `receipt_digest` | str | SHA-256 identifiers only; **not** proofs |
| `nonce` | int | quote nonce |
| `memo` / `chain_id` | str | memo + network binding |

`verify_receipt` checks, in order: dict shape; required fields present;
`amount_i64` is an `int` (rejects `float`) and > 0; quote/payer/recipient match;
`public_key` hashes to `payer`; `seller_public_key` hashes to the quote
`recipient` (`SELLER_ADDRESS_MISMATCH`); the wire amount equals `amount_i64`
and the payer's Ed25519 signature verifies over the transfer
(`INVALID_TRANSFER_SIGNATURE`); the seller's Ed25519 signature verifies over
the receipt (`INVALID_RECEIPT_SIGNATURE`). It is pure — it never calls the
transport. A SHA-256 digest is never accepted as proof: anyone can recompute
one after changing a field.

## Replay rejection (client-side only)

`Rip302ReferenceClient.spent_receipts` is a client-side ledger of spent receipt
ids:

1. `submit_payment` checks the ledger **before** touching the transport.
2. If the `receipt_id` is already present, it returns an explicit error dict
   `{"ok": False, "error": "...", "code": "REPLAY", "receipt_id": ...}` and
   performs **no POST**.
3. Verification failure also returns an explicit error dict and performs no POST.
4. On a 402 / payment-required response the receipt is **not** marked spent, so
   the payer can retry after funding.
5. Only an accepted submission records the `receipt_id`.

By default the ledger is in memory and belongs to one client object. Pass
`ledger_path="spent.json"` to keep it in a JSON file (re-read before each check,
replaced atomically on each write) so a restart, or a second client given the
same file, still refuses a spent receipt.

**This is not double-spend protection.** A client with a different ledger file,
or no ledger, will submit the same receipt again, and two processes racing on
one file can both pass the check. The node has to enforce single use itself;
that enforcement is outside this example.

The ledger keys on `receipt_id`, not `quote_id`: a different receipt for the
same quote is still accepted.

## Tests (`tests/test_rip302_reference_client.py`)

- `test_quote_sign_receipt_verify_happy_path` — advertise -> quote -> signed
  transfer (int `amount_i64`) -> receipt verify (pure, zero POSTs).
- `test_same_receipt_used_twice_rejected_client_side_no_post` — second submit of
  the same receipt returns `code:"REPLAY"` and POST count stays 1.
- `test_replay_error_dict_is_explicit_and_no_post_even_when_transport_would_402`
  — replay rejection consults the ledger before the transport, so an armed 402
  transport is never reached.
- `test_402_path_returns_explicit_error_and_receipt_not_spent` — 402 returns
  `code:"PAYMENT_REQUIRED"`/`status:402` and the receipt remains unspent and
  retryable.
- `test_transport_generic_error_is_explicit_and_not_spent` — non-402 node error
  returns `code:"TRANSPORT_ERROR"` and does not mark spent.
- `test_malformed_receipt_*` — missing fields / float amount / bad receipt sig /
  bad transfer sig / quote mismatch / non-dict all return explicit error dicts
  and zero POSTs.
- `test_tampered_field_rejected_no_post`,
  `test_attacker_recomputing_digest_after_tamper_is_rejected`,
  `test_receipt_signed_by_a_different_key_rejected`,
  `test_payer_transfer_signature_is_really_checked` — the proofs are Ed25519
  signatures; a recomputed digest or another party's key is refused.
- `test_two_clients_sharing_a_ledger_file_reject_replay` — a second client
  object with the same `ledger_path` refuses a spent receipt;
  `test_without_a_ledger_file_a_second_client_does_not_know` records the limit
  of the in-memory default.
- `test_advertise_rejects_float_price`, `test_quote_copies_int_price` — money
  typing at the boundary.
- `test_client_file_has_no_float_literal_on_money` — greps the client file for
  float numeric literals (after stripping IPv4 hosts) and asserts none exist;
  also asserts no `float(` call on an amount.
- `test_amounts_stay_int_through_full_flow` — quote price, payload `amount_i64`,
  receipt `amount_i64`/`fee_i64`, and the submit result are all `int` (not bool).

Run from repo root:

```
python -m pytest tests/test_rip302_reference_client.py -q
python -m ruff check docs/examples/rip302_reference_client.py tests/test_rip302_reference_client.py --select E9,F63,F7,F82
```

## What this example does not do

Nothing here has been run against a node. The RIP-302 job API in bounty #685
(`/agent/jobs`, claim, deliver, accept, reputation) is not called at all, and
`/wallet/transfer/signed` is only ever "posted" to `MockTransport`. A real run
needs funded wallets on a node and has not been done. Treat this as a worked
example of the checks, not as an integration or a demo of the marketplace.
