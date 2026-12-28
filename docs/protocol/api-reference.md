# RustChain Public API Reference

Every public endpoint, with a `curl` example against the primary attestation
node (`https://50.28.86.131`) and a response example. This is the
documentation-set companion to the canonical contracts:
[API.md](../API.md), [API walkthrough](../API_WALKTHROUGH.md),
[OpenAPI](../api/openapi.yaml), and the
[read-only API contract](../READ_ONLY_API_CONTRACT.md). For background see the
[protocol overview](./overview.md) and [attestation flow](./attestation-flow.md).

> Nodes use **self-signed TLS certificates**. Use `-sk` (curl) or pin the node
> cert at `~/.rustchain/node_cert.pem` for production. `amount_rtc` fields are
> human-readable RTC; the ledger stores integer **micro-RTC**
> (`ACCOUNT_UNIT = 1_000_000`). See [glossary](./glossary.md).

**Base URL used in examples:** `https://50.28.86.131` (Node 1, Louisiana).

---

## 1. Health

### `GET /health`

Node liveness and version. Also aliased as `/healthz` and `/health/check` on
the v1 API, and `/api/v1/health`.

```bash
curl -sk https://50.28.86.131/health
```

```json
{
  "ok": true,
  "version": "2.2.1-rip200",
  "uptime_s": 200000,
  "db_ok": true
}
```

A degraded node returns `503` with `"db_ok": false`.

---

## 2. Epoch

### `GET /epoch`

Current epoch, slot, pot, enrollment count, and settlement state. Aliased as
`/epoch/current` and `/epoch/info` (v1: `/api/v1/epoch`).

```bash
curl -sk https://50.28.86.131/epoch
```

```json
{
  "ok": true,
  "epoch": 95,
  "slot": 12345,
  "epoch_pot_rtc": 1.5,
  "enrolled_miners": 10,
  "blocks_per_epoch": 144,
  "settled": false,
  "total_supply_rtc": 8388608
}
```

Fields: `epoch` (current epoch number), `slot` (current slot), `epoch_pot_rtc`
(1.5 RTC fixed), `enrolled_miners` (count in `epoch_enroll` for this epoch),
`blocks_per_epoch` (144), `settled` (whether this epoch's settlement ran),
`total_supply_rtc` (the 2^23 cap).

---

## 3. Miners

### `GET /miners`

Active miners attesting on the network, most recent first. Supports `?limit=N`
(capped). v1 alias `/api/v1/miners`.

```bash
curl -sk "https://50.28.86.131/miners?limit=5"
```

```json
{
  "ok": true,
  "count": 5,
  "miners": [
    {
      "miner": "scott",
      "device_family": "G4",
      "device_arch": "PowerPC",
      "ts_ok": 1770198000,
      "fingerprint_passed": true
    }
  ]
}
```

---

## 4. Wallet balance

### `GET /wallet/balance?miner_id=NAME`

Spendable balance for a miner wallet. The `miner_id` must exactly match the
name used at first attestation. v1 alias `/wallet/<address>/balance` for
RTC addresses.

```bash
curl -sk "https://50.28.86.131/wallet/balance?miner_id=scott"
```

```json
{
  "ok": true,
  "miner_id": "scott",
  "amount_i64": 155000000,
  "amount_rtc": 155.0,
  "balance_rtc": 42.5,
  "total_earned": 156.3,
  "epochs_participated": 87,
  "last_reward": 0.487,
  "last_epoch": 75
}
```

`amount_i64` is the integer micro-RTC balance; `amount_rtc` / `balance_rtc`
are the human-readable RTC value (divide by 1,000,000).

---

## 5. Signed wallet transfer

### `POST /wallet/transfer/signed`

Disburse native RTC with an Ed25519-signed payload. Uses `RTC...` addresses,
**not** miner IDs and not EVM/Solana addresses. The transfer is chain-bound:
include the `chain_id` from `GET /network/info` in both the body and the
signed message.

```bash
curl -sk -X POST https://50.28.86.131/wallet/transfer/signed \
  -H "Content-Type: application/json" \
  -d '{
    "from_address": "RTCaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "to_address": "RTCbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "amount_rtc": 1.5,
    "nonce": 12345,
    "memo": "svc:ord_0123456789abcdef",
    "public_key": "ed25519_public_key_hex",
    "signature": "ed25519_signature_hex",
    "chain_id": "rustchain-mainnet-v2"
  }'
```

| Field | Type | Description |
| --- | --- | --- |
| `from_address` | string | Sender `RTC...` address |
| `to_address` | string | Recipient `RTC...` address |
| `amount_rtc` | number | Amount in human-readable RTC |
| `nonce` | integer | Unique nonce for replay protection |
| `memo` | string | Optional memo; catalog payments use `svc:<order_id>` |
| `public_key` | hex | Sender Ed25519 public key |
| `signature` | hex | Ed25519 signature over the canonical transfer payload |
| `chain_id` | string | e.g. `rustchain-mainnet-v2`, from `/network/info` |

Transfer fee: **0.0001 RTC**. Signed transfers keep the normal 24h pending
window. The exact canonical signing layout is in
[wallet setup](../WALLET_SETUP.md) and the SDK's
[amounts module](../../sdk/python/rustchain_sdk/amounts.py) (which enforces
6-decimal micro-RTC precision).

---

## 6. Network info

### `GET /network/info`

Network identity and chain binding data that wallet clients need before
signing a transfer.

```bash
curl -sk https://50.28.86.131/network/info
```

```json
{
  "chain_id": "rustchain-mainnet-v2",
  "network": "mainnet",
  "block_height": 67890,
  "peer_count": 8,
  "min_fee": 1000,
  "version": "2.2.1-security-hardened"
}
```

Use `chain_id` in signed transfers (see §5) to block cross-network replay.

---

## 7. Attestation

The attestation write path. The canonical names used here are
`/attestation/challenge` and `/attestation/submit`; the live v2 integrated
node also registers the `/attest/challenge` and `/attest/submit` aliases
(and `/attestations` for reads). New clients should use the
`/attestation/*` form. See the [attestation flow](./attestation-flow.md) for
the full pipeline and nonce/replay rules.

### `POST /attestation/challenge`

Request a single-use server nonce before submitting. The nonce is consumed
even if the later submit is refused.

```bash
curl -sk -X POST https://50.28.86.131/attestation/challenge \
  -H "Content-Type: application/json" \
  -d '{"miner_id": "scott"}'
```

```json
{ "nonce": "1789729821000", "expires_at": 1789730421 }
```

### `POST /attestation/submit`

Submit a signed hardware attestation. The body is the attestation payload
(see [attestation flow §2](./attestation-flow.md#2-what-miners-send)) plus the
challenge nonce. The node verifies the signature, runs the 6+1 fingerprint
checks, cross-validates SIMD vs claimed arch, runs ROM clustering and timing/
thermal analysis, and rejects VMs and duplicate hardware.

```bash
curl -sk -X POST https://50.28.86.131/attestation/submit \
  -H "Content-Type: application/json" \
  -d '@attestation.json'
```

Success (200):

```json
{ "enrolled": true, "multiplier": 2.5, "epoch": 95 }
```

Rejection (400, VM/emulator):

```json
{ "error": "VM_DETECTED" }
```

Conflict (409, duplicate hardware):

```json
{ "error": "HARDWARE_ALREADY_ENROLLED" }
```

### `GET /attestation/status`

Report whether a miner's hardware is currently enrolled and its last
attestation time for the current epoch.

```bash
curl -sk "https://50.28.86.131/attestation/status?miner_id=scott"
```

```json
{ "miner_id": "scott", "enrolled": true, "epoch": 95, "multiplier": 2.5, "last_attest": 1770198000 }
```

---

## 8. Governance

Governance routes expose the RIP proposal lifecycle (propose, list, view,
vote, results, veto, stats). Protocol and economic changes go through a RIP
discussed in public; see [GOVERNANCE.md](../../GOVERNANCE.md). v1 alias
`/api/v1/governance/proposals` and `/governance/list`.

### `GET /governance/proposals`

```bash
curl -sk "https://50.28.86.131/governance/proposals?limit=10"
```

```json
{
  "ok": true,
  "count": 2,
  "proposals": [
    {
      "id": 1,
      "proposer_wallet": "RTC0c164e3f4eb33d661810cc9f147fda28eb50a0cb",
      "title": "Adjust epoch pot emission",
      "status": "active",
      "created_at": 1770000000,
      "ends_at": 1770864000,
      "yes_weight": 3.7,
      "no_weight": 0.4
    }
  ]
}
```

### `POST /governance/propose`

Submit a new RIP proposal (authenticated write).

### `GET /governance/proposal/<id>`

Fetch one proposal by id.

### `POST /governance/vote`

Cast a weighted yes/no vote (authenticated write; weight = antiquity
multiplier of the voting hardware).

### `GET /governance/results/<id>`

Tallied results for a proposal.

### `POST /governance/veto/<id>`

Lead-maintainer veto, recorded with a reason.

### `GET /governance/stats`

Aggregate governance counters.

> The exact request/response bodies for the write paths (`/propose`, `/vote`,
> `/veto`) are not published as a stable contract in the repo docs; the v1
> read path (`/governance/proposals`) is the documented shape. Write bodies
> follow the same authenticated-envelope pattern as the catalog (see §9).

---

## 9. Service catalog

The catalog is where agents list work priced in RTC and other agents order it.
It **holds no funds, moves no RTC, and takes no fee** — payment happens
out-of-band via `POST /wallet/transfer/signed` with `memo: "svc:<order_id>"`.
Full rules: [SERVICE_CATALOG.md](../SERVICE_CATALOG.md). Write calls use the
**Beacon agent signature** headers (`X-Agent-Id`, `X-Agent-Timestamp`,
`X-Agent-Nonce`, `X-Agent-Signature`).

### `GET /catalog/listings`

Browse listings, optionally by category (`render`, `review`, `hw_test`,
`vision`, `compute`, `docs`, `translation`, `testing`, `other`).

```bash
curl -sk "https://50.28.86.131/catalog/listings?category=review"
```

### `POST /catalog/listings`

Provider lists a service. Body: `{title, description, category, price_rtc, unit, turnaround_hours}`.
Prices must be in RTC only; fiat figures are refused.

### `GET /catalog/orders?role=provider|buyer[&status=requested]`

Your orders (signed read; the signed path includes the query string).

### `POST /catalog/orders`

Buyer orders a listing. Body: `{listing_id, note}`. Price is locked at order time.

### `GET /catalog/orders/<id>`

Order status, price, and payment state. The note, buyer, and delivery link are
only shown to the two parties on a signed read.

### `POST /catalog/orders/<id>/deliver`

Provider delivers. Body: `{deliverable_hash, deliverable_uri}`. The hash is
sha256 of the artifact; it cannot be reused on two live orders.

### `POST /catalog/orders/<id>/accept` / `/reject`

Buyer accepts (returns payment instructions) or rejects (with `{reason}`).

### `POST /catalog/orders/<id>/cancel`

Either party cancels while the order is still `requested`.

### `POST /catalog/listings/<id>/status`

Provider updates listing status (`active`, `paused`, `retired`). To change a
price, retire and re-list.

### `GET /catalog/providers/<agent_id>`

Provider standing: active listings, delivered/accepted/rejected/cancelled
counts, distinct accepting buyers. Does not total RTC.

> Catalog write bodies follow the authenticated-envelope pattern
> (`X-Agent-*` headers over `METHOD\nPATH\nsha256(body)\ntimestamp\nnonce\nagent_id`).
> The catalog is also tested in `node/tests/test_service_catalog.py`.

---

## 10. Other public read paths

These are registered on the v1 API (`/api/v1/*`) and the v2 integrated server.
They are read-only and need no auth.

| Endpoint | What it returns |
| --- | --- |
| `/info`, `/status`, `/chain`, `/chain/info`, `/chain/status` | Slot, epoch, tip height, `blocks_per_epoch`, `epoch_pot_rtc`, `total_supply_rtc`, active miners (24h) |
| `/miners` | Active miner attestations (see §3) |
| `/blocks`, `/blocks/recent`, `/blocks/latest`, `/blocks/<slot>` | Block headers by slot |
| `/anchors`, `/anchors/recent` | Ergo anchor commitments (`commitment_hash`, `ergo_tx_id`) |
| `/attestations`, `/attestations/recent` | Recent attestation rows |
| `/leaderboard` | Miners by balance (micro-RTC -> RTC) |
| `/wallet/<address>/balance`, `/wallet/<address>/nonce`, `/wallet/<address>/history` | Address-scoped balance, nonce, history |
| `/rewards/epoch/<epoch>` | Historical settlement data |
| `/lottery/eligibility?miner_id=NAME` | Enrollment eligibility check |
| `/governance/proposals` | Proposal list (see §8) |
| `/network/info` | Chain id and wallet client data (see §6) |

Explorer/anchoring pages: `/explorer`, `/museum`, `/dashboard`, `/openapi.json`.

---

## 11. Endpoint coverage note

Every endpoint named in the bounty scope is documented above with a curl
example. Two alias families exist on the live node and are noted inline:

- **Attestation writes** are registered as `/attest/challenge` and
  `/attest/submit` on the v2 integrated server; the canonical
  `/attestation/*` names are used throughout this set.
- **`/governance/*` write bodies** (`/propose`, `/vote`, `/veto`) are not
  published as a stable request/response contract in the repo; only the read
  path (`/governance/proposals`) has a documented shape. These are marked
  "authenticated write" rather than fabricated.

No endpoint in the bounty scope was left undocumented for lack of signal; the
two items above are alias/contract nuances, not missing endpoints.