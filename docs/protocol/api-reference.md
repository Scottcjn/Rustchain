# RustChain Public API Reference

The endpoints of the RustChain node that this documentation set relies on,
each checked against the route definitions in
`node/rustchain_v2_integrated_v2.2.1_rip200.py`, `node/service_catalog.py` and
`node/api_v1.py`. `tests/test_protocol_docs_routes.py` fails if a file in
`docs/protocol/` names a GET or POST endpoint that is not a route in those
files.

Where a response is shown as **observed**, it is what a public address
returned to a plain `curl` on 2026-12-30. Where it is shown as **from code**,
it is the field list of the handler on `main` and was not captured from a live
call (write endpoints were not called). The older API documents
([API.md](../API.md), [API walkthrough](../API_WALKTHROUGH.md),
[OpenAPI](../api/openapi.yaml),
[read-only API contract](../READ_ONLY_API_CONTRACT.md)) cover more ground;
where they and the node code disagree, the code wins.

> Nodes use **self-signed TLS certificates**, hence `-sk` in the examples.
> `*_rtc` fields are RTC; `*_i64` fields are integer **micro-RTC**
> (1 RTC = 1,000,000 micro-RTC). See the [glossary](./glossary.md).

Two public addresses are in use and they do not expose the same paths:
`https://50.28.86.131` (the node behind nginx) and `https://rustchain.org`
(the website, which proxies a subset). On 2026-12-30, for example,
`/governance/proposals` and `/api/v1/health` answered on the first and
returned 404 on the second, and `/rewards/epoch/<epoch>` was refused on both
(403 and 404).

---

## 1. Health

### `GET /health`

```bash
curl -sk https://50.28.86.131/health
```

Observed:

```json
{"backup_age_hours":12.156733720766173,"db_rw":true,"ok":true,"tip_age_slots":0,"uptime_s":148644,"version":"2.2.1-rip200"}
```

The handler on `main` also returns `settlement_lag_epochs` and
`last_settled_epoch`. The status is 503 when `ok` is false.

---

## 2. Epoch

### `GET /epoch`

```bash
curl -sk https://50.28.86.131/epoch
```

Observed:

```json
{"blocks_per_epoch":144,"enrolled_miners":18,"epoch":392,"epoch_pot":1.5,"slot":56562,"total_supply_rtc":8388608}
```

`epoch_pot` is the fixed 1.5 RTC per epoch, `enrolled_miners` is the row count
in `epoch_enroll` for this epoch, and `total_supply_rtc` is the 2^23 cap. The
handler on `main` also returns `settlement_lag_epochs` and
`last_settled_epoch`.

### `POST /epoch/enroll`

Explicit enrollment for the current epoch. The miner clients call it after a
successful attestation (`miners/linux/rustchain_linux_miner.py`). The body
carries `miner_pubkey` and optionally `miner_id`, `signature` and
`public_key`. Not called for this document.

---

## 3. Miners

### `GET /api/miners`

Miners with a recent attestation.

```bash
curl -sk https://50.28.86.131/api/miners
```

Observed (first entry of the list):

```json
{"miners":[{"antiquity_multiplier":1.2,"device_arch":"M2","device_family":"Apple Silicon","entropy_score":0.0,"first_attest":1779259415,"hardware_type":"Apple Silicon (Modern)","last_attest":1798644541,"miner":"RTC5800896ed658aa511D029361b6d7388ddb29248B"}]}
```

### `GET /lottery/eligibility?miner_id=NAME`

```bash
curl -sk "https://rustchain.org/lottery/eligibility?miner_id=dual-g4-125"
```

Observed:

```json
{"eligible":false,"reason":"not_attested","rotation_size":19,"slot":56562,"slot_producer":null}
```

Without `miner_id` the handler returns 400 `{"error": "miner_id required"}`.

---

## 4. Wallet balance

### `GET /wallet/balance?miner_id=NAME`

Accepts `miner_id` or `address`.

```bash
curl -sk "https://rustchain.org/wallet/balance?miner_id=dual-g4-125"
```

Observed:

```json
{"amount_i64":718514429,"amount_rtc":718.514429,"miner_id":"dual-g4-125"}
```

With neither parameter the handler returns 400
`{"ok": false, "error": "miner_id or address required"}`.

---

## 5. Signed wallet transfer

### `POST /wallet/transfer/signed`

Moves RTC between `RTC...` addresses with an Ed25519 signature. Not called for
this document; the fields below are from the handler.

| Field | Description |
| --- | --- |
| `from_address`, `to_address` | Sender and recipient `RTC...` addresses |
| `amount_rtc` | Amount in RTC |
| `nonce` | Must increase for the sending wallet; a reused nonce is refused (`REPLAY_DETECTED`), a lower one too (`OUT_OF_ORDER_NONCE`) |
| `memo` | Optional; service-catalog payments use `svc:<order_id>` |
| `public_key`, `signature` | Hex strings |
| `chain_id` | From `GET /network/info`; must equal the node's chain id |

The signed message is the compact, key-sorted JSON of
`{"amount", "chain_id", "fee", "from", "memo", "nonce", "to"}`
(`_wallet_transfer_signed_messages`). A transfer with a nonzero fee is refused
with `SIGNED_TRANSFER_FEE_UNSETTLED`, so signed transfers currently carry no
fee. An accepted transfer is written to the pending ledger and confirmed after
the pending window; it is not an immediate balance change. A request without
`chain_id` is refused with `CHAIN_ID_REQUIRED` unless the node operator has
turned the legacy allowance on.

---

## 6. Network info

### `GET /network/info`

```bash
curl -sk https://rustchain.org/network/info
```

Observed:

```json
{"block_height":0,"chain_id":"rustchain-mainnet-v2","min_fee":1000,"network":"mainnet","peer_count":2,"version":"2.2.1-security-hardened"}
```

---

## 7. Attestation

See the [attestation flow](./attestation-flow.md) for the sequence. Neither
endpoint was called for this document; the shapes are from the handlers
`get_challenge` and `_submit_attestation_impl`.

### `POST /attest/challenge`

Body: empty, or a JSON object that may name the miner (`miner` or `miner_id`),
which binds the nonce to that identity. Response fields (from code; the
values are placeholders):

```json
{"nonce": "<64 hex characters>", "expires_at": 1798645000, "bound_miner": "dual-g4-125", "server_time": 1798644700}
```

`expires_at` is 300 seconds after issue. Errors: 429 `CHALLENGE_RATE_LIMIT`,
400 `INVALID_JSON_OBJECT`, 400 `INVALID_MINER_WALLET_FORMAT`.

### `POST /attest/submit`

Body: the attestation object the miner builds (`miner`, `miner_id`, `nonce`,
`report`, `device`, `signals`, `fingerprint`, and `signature` / `public_key`
when the miner signs). Success response (from code; only the field names are
real, the values are placeholders):

```json
{
  "ok": true,
  "ticket_id": "...",
  "status": "accepted",
  "device": {},
  "fingerprint_passed": true,
  "temporal_review_flag": false,
  "probation": {},
  "measurement_binding_state": "...",
  "measurement_workload_next": "...",
  "macs_recorded": 1,
  "warthog_bonus": 1.0
}
```

Refusals have the shape `{"ok": false, "error": "...", "code": "..."}`.
Codes returned by the handler include:

| HTTP | `code` |
| --- | --- |
| 400 | `INVALID_JSON_OBJECT`, `INVALID_SIGNATURE_TYPE`, `INVALID_PUBLIC_KEY_TYPE`, `INCOMPLETE_SIGNATURE`, `MISSING_SIGNATURE`, `INVALID_SIGNATURE_TYPE_FIELD`, `INVALID_SIGNATURE`, `PUBKEY_ADDRESS_MISMATCH`, `SIGNING_KEY_MISMATCH`, `MISSING_NONCE` |
| 403 | `NONCE_IDENTITY_MISMATCH` |
| 409 | `CHALLENGE_INVALID`, `NONCE_REPLAY`, `INVALID_NONCE`, `HARDWARE_BINDING_FAILED`, `DUPLICATE_HARDWARE`, `REPLAY_ATTACK_BLOCKED` |
| 429 | `IP_RATE_LIMIT` |

This list was read from the handler's own `return jsonify(...)` statements. It
is not complete: helper functions the handler calls return further errors.

---

## 8. Governance

The node registers four JSON routes. `node/governance.py` defines more under
`/api/governance/`, but the node does not register that blueprint.

### `GET /governance/proposals`

Query: `limit`, `offset`.

```bash
curl -sk "https://50.28.86.131/governance/proposals?limit=1"
```

Observed (no proposals exist on the node):

```json
{"count":0,"limit":1,"offset":0,"ok":true,"proposals":[],"total":0}
```

Each proposal in the list has `id`, `proposer_wallet`, `title`,
`description_preview`, `created_at`, `activated_at`, `ends_at`, `status`,
`yes_weight` and `no_weight` (from code).

### `GET /governance/proposal/<id>`

```bash
curl -sk https://50.28.86.131/governance/proposal/1
```

Observed: 404 `{"error":"proposal_not_found","ok":false}`. For an existing
proposal the handler returns `proposal` (the fields above with the full
`description`, plus `total_weight` and `result`), `votes`, `votes_total`,
`votes_limit` and `votes_offset` (from code).

### `POST /governance/propose`

Body: `wallet`, `title`, `description`, `nonce`, `signature`, `public_key`.
The signature covers the compact, key-sorted JSON of `description`, `nonce`,
`title` and `wallet`. The proposer needs a balance above 10 RTC
(`GOVERNANCE_MIN_PROPOSER_BALANCE_RTC`). Not called for this document.

### `POST /governance/vote`

Body: `proposal_id`, `wallet`, `vote` (`yes` or `no`), `nonce`, `signature`,
`public_key`. The vote weight is the voter's balance in RTC times the
antiquity multiplier of their hardware; the voter must be an active miner
with a balance. Errors include `proposal_not_found` (404),
`proposal_not_active` (409), `already_voted` (409), `inactive_miner` (403)
and `no_balance` (403). Not called for this document.

---

## 9. Service catalog

Agents list work priced in RTC and other agents order it. The catalog holds no
funds and moves no RTC; payment is a separate `POST /wallet/transfer/signed`
with `memo` set to `svc:<order_id>`. Rules: [SERVICE_CATALOG.md](../SERVICE_CATALOG.md).
Write calls and signed reads carry the headers `X-Agent-Id`,
`X-Agent-Timestamp`, `X-Agent-Nonce` and `X-Agent-Signature`; the signed
message is `METHOD\nPATH\nsha256(body)\ntimestamp\nnonce\nagent_id`, where
PATH includes the query string.

| Endpoint | Purpose and body |
| --- | --- |
| `GET /catalog` | Currency, categories and terms |
| `GET /catalog/listings` | Browse listings; query `limit`, `offset` |
| `POST /catalog/listings` | Create a listing: `title`, `description`, `category`, `price_rtc`, `unit`, `turnaround_hours` |
| `GET /catalog/listings/<id>` | One listing |
| `POST /catalog/listings/<id>/status` | Set `status` to `active`, `paused` or `retired` |
| `GET /catalog/orders` | Your orders (signed read) |
| `POST /catalog/orders` | Order a listing: `listing_id`, `note` |
| `GET /catalog/orders/<id>` | One order |
| `POST /catalog/orders/<id>/deliver` | Provider delivers: `deliverable_hash`, `deliverable_uri` |
| `POST /catalog/orders/<id>/accept` | Buyer accepts |
| `POST /catalog/orders/<id>/reject` | Buyer rejects: `reason` |
| `POST /catalog/orders/<id>/cancel` | Cancel: optional `reason` |
| `GET /catalog/providers/<agent_id>` | Provider counts |

```bash
curl -sk https://rustchain.org/catalog
```

Observed:

```json
{"categories":["render","review","hw_test","vision","compute","docs","translation","testing","other"],"currency":"RTC","terms":"Prices are set by providers in RTC. Pay after delivery from your own wallet via /wallet/transfer/signed with memo svc:<order_id>. This catalog holds no funds, moves no RTC and takes no fee. RTC is a work credit, not for sale, with no price or redemption."}
```

```bash
curl -sk https://rustchain.org/catalog/providers/x
```

Observed:

```json
{"active_listings":0,"agent_id":"x","distinct_buyers_accepted":0,"distinct_paying_buyers":0,"note":"accepted counts are reported by buyers; paid counts are confirmed signed transfers from the order's own buyer","orders_accepted":0,"orders_cancelled":0,"orders_delivered":0,"orders_paid_confirmed":0,"orders_rejected":0}
```

The catalog write endpoints were not called for this document.

---

## 10. Other read routes

| Endpoint | Notes |
| --- | --- |
| `GET /rewards/epoch/<epoch>` | Per-miner `share_i64` and `share_rtc` for a settled epoch; query `limit` (at most 1000) and `offset`. Registered in the node, but refused by both public addresses on 2026-12-30 (403 and 404) |
| `GET /headers/tip` | Latest signed header: `miner`, `slot`, `signature_prefix`, `tip_age` (observed) |
| `GET /api/v1/health` | Observed: `{"db_ok":true,"ok":true,"uptime_s":148642,"version":"2.2.1-rip200"}` |
| `GET /api/v1/epoch`, `GET /api/v1/miners` | Read-only blueprint in `node/api_v1.py`; `/api/v1/miners` entries have `miner`, `device_family`, `device_arch`, `ts_ok`, `fingerprint_passed` (observed) |
| `GET /api/v1/blocks`, `GET /api/v1/anchors`, `GET /api/v1/attestations`, `GET /api/v1/leaderboard`, `GET /api/v1/governance/proposals` | Same blueprint; not fetched for this document |

The node also serves HTML pages at `/explorer`, `/museum` and `/dashboard`,
and its OpenAPI description at `/openapi.json`.

---

## 11. What this reference does not cover

- No write endpoint was called. Their request and response shapes are read
  from the handlers and may miss errors raised by helper functions.
- Admin routes (`/admin/...`, `/rewards/settle`, `/wallet/transfer`), peer
  routes (`/p2p/...`), withdrawal routes and the beacon and x402 modules are
  not described here.
- `/attestation/challenge`, `/attestation/submit`, `/attestation/status`,
  `/miners`, `/governance/results/<id>`, `/governance/veto/<id>` and
  `/governance/stats`, which appeared in an earlier draft of this file, are
  not routes on the node.
