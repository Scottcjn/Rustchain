# RIP-302 Agent Economy flow (reference client)

This document describes the agent-to-agent payment flow implemented by the
in-process reference client [`tools/rip302_demo_client.py`](../tools/rip302_demo_client.py)
and verified by [`tests/test_rip302_demo_client.py`](../tests/test_rip302_demo_client.py).

It is the *honest, runnable-from-any-box* half of bounty
[#685](https://github.com/Scottcjn/rustchain-bounties/issues/685). The bounty's
**live** half (POST `/agent/jobs` and `/wallet/transfer/signed` against
`50.28.86.131`) is **not** executed here — see
[Live demo requires funded wallets on the node](#live-demo-requires-funded-wallets-on-the-node).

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
    participant C as Counterparty
    participant R as rip302_demo_client (in-process)
    participant T as MockTransport (node stand-in)

    A->>R: advertise_capability(service, price_micro_rtc:int)
    R-->>A: advertisement {service_id, agent_wallet, price_micro_rtc, endpoint, chain_id}
    C->>R: request_quote(advertisement, payer, recipient, nonce)
    R-->>C: quote {quote_id, payer, recipient, price_micro_rtc:int, nonce, expires_at}
    A->>R: build_signed_transfer(quote) -> sign_transfer wire payload
    R-->>A: payload {from, to, amount_i64:int, fee_i64:int, signature, public_key, nonce, memo, chain_id}
    A->>R: issue_receipt(quote, payload) -> receipt {receipt_id, amount_i64:int, transfer_digest, receipt_sig}
    C->>R: verify_receipt(receipt, quote)
    R-->>C: (True, {}) -- pure, never POSTs
    A->>R: submit_payment(quote, receipt)
    R->>T: POST /wallet/transfer/signed (only if receipt_id unspent)
    alt receipt_id already in spent_receipts (x402 double-spend)
        R-->>A: {ok:False, code:"REPLAY", receipt_id} -- NO POST
    else node returns 402 payment required
        R-->>A: {ok:False, code:"PAYMENT_REQUIRED", status:402} -- receipt NOT marked spent (retryable)
    else node returns generic error
        R-->>A: {ok:False, code:"TRANSPORT_ERROR"} -- receipt NOT marked spent
    else node accepts
        R->>R: spent_receipts[receipt_id] = {quote_id, tx_hash}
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
| `fee_i64` | int | integer micro-RTC fee (0 in the demo) |
| `signature` | str | Ed25519 signature over the canonical transfer message |
| `public_key` | str | payer public key (derives to `from`) |
| `nonce` | int | the quote nonce, carried as `str(nonce)` in the signed message |
| `memo` / `chain_id` | str | memo + network binding |

### Receipt (proof of payment)
| Field | Type | Meaning |
|---|---|---|
| `receipt_id` | str | unique receipt identifier (the x402 ledger key) |
| `quote_id` | str | binds the receipt to one quote |
| `payer` / `recipient` | str | RTC addresses (must match the quote) |
| `amount_i64` | **int** | integer micro-RTC amount (must equal quote `price_micro_rtc`) |
| `amount_wire` / `fee_wire` | float | SDK wire floats, digest-bound only (never the money) |
| `transfer_sig` | str | payer's `sign_transfer` signature, carried verbatim |
| `transfer_digest` | str | SHA-256 of the canonical transfer message (binds every transfer field + sig) |
| `receipt_sig` | str | SHA-256 of the canonical receipt message (integrity root) |
| `public_key` | str | payer public key (derives to `payer`) |
| `nonce` | int | quote nonce |
| `memo` / `chain_id` | str | memo + network binding |

`verify_receipt` checks, in order: dict shape; required string fields present;
`amount_i64` is an `int` (rejects `float`) and > 0; quote/payer/recipient match;
`public_key` derives to `payer`; `transfer_digest` recompute matches
(`INVALID_TRANSFER_SIGNATURE`); `receipt_sig` recompute matches
(`INVALID_RECEIPT_SIGNATURE`). It is pure — it never calls the transport.

## x402 replay rule (double-spend rejection)

A receipt id may be spent **exactly once**. `Rip302DemoClient.spent_receipts` is
the client-side x402 ledger:

1. `submit_payment` checks `spent_receipts` **before** touching the transport.
2. If the `receipt_id` is already present, it returns an **explicit error dict**
   `{"ok": False, "error": "...", "code": "REPLAY", "receipt_id": ...}` and
   performs **no POST** (`transport.posts` length is unchanged).
3. Verification failure also returns an explicit error dict and performs no POST.
4. On a node 402 / payment-required the receipt is **not** marked spent, so the
   payer can retry after funding — a 402 never strands a receipt.
5. Only a successful node acceptance inserts the `receipt_id` into
   `spent_receipts`.

The ledger keys on `receipt_id`, not `quote_id`: a different receipt for the
same quote is still spendable, but the same receipt twice is never accepted.

## Tests (`tests/test_rip302_demo_client.py`)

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
- `test_advertise_rejects_float_price`, `test_quote_copies_int_price` — money
  typing at the boundary.
- `test_client_file_has_no_float_literal_on_money` — greps the client file for
  float numeric literals (after stripping IPv4 hosts) and asserts none exist;
  also asserts no `float(` call on an amount.
- `test_amounts_stay_int_through_full_flow` — quote price, payload `amount_i64`,
  receipt `amount_i64`/`fee_i64`, and the submit result are all `int` (not bool).

Run from repo root:

```
python -m pytest tests/test_rip302_demo_client.py -q
python -m ruff check tools/rip302_demo_client.py tests/test_rip302_demo_client.py --select E9,F63,F7,F82
python -m py_compile tools/rip302_demo_client.py tests/test_rip302_demo_client.py
```

## Live demo requires funded wallets on the node

The bounty body's live half is real agent-economy traffic against the node at
`50.28.86.131` (POST `/agent/jobs` to lock escrow, POST `/wallet/transfer/signed`
to move RTC). That requires:

- **funded wallets** on the node (the payer must hold `reward + 5% platform fee`
  in escrow, and a live transfer needs spendable balance), and
- **unfiltered egress** from this box to `50.28.86.131:443` (AdGuard-filtered
  egress here blocks it).

Neither is provable from this box, so this PR deliberately does **not** claim a
live demo. It ships the in-process reference half — the full quote ->
signed-transfer payload (integer micro-RTC) -> receipt verify -> x402 replay
rejection flow, with an honest note here instead of a fabricated live run.
