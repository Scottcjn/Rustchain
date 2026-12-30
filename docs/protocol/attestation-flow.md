# RustChain Attestation Flow

Attestation is how a miner reports its hardware to a node and becomes eligible
for an epoch's reward. This file describes the request sequence, the payload
the reference miner sends and what the node answers. It is written from
`node/rustchain_v2_integrated_v2.2.1_rip200.py` (handlers `get_challenge`,
`_submit_attestation_impl`, `enroll_epoch`) and
`miners/linux/rustchain_linux_miner.py`. Companion files:
[protocol overview](./overview.md), [epoch settlement](./epoch-settlement.md),
[API reference](./api-reference.md).

> An attestation is validated input, not a credential, and passing the checks
> is evidence against emulation, not proof of physical hardware.

## 1. Sequence

```mermaid
sequenceDiagram
    participant C as Miner client
    participant N as Node
    participant DB as Node database

    C->>C: Collect device info and run fingerprint checks
    C->>N: POST /attest/challenge
    N->>DB: Store nonce (expires in 300 s, optionally bound to the miner)
    N-->>C: nonce, expires_at, bound_miner, server_time
    C->>N: POST /attest/submit (attestation with the nonce)
    N->>N: Check signature fields, rate limit, nonce
    N->>DB: Hardware binding check
    N->>N: Validate fingerprint evidence
    alt accepted
        N->>DB: Record attestation (miner_attest_recent)
        N->>DB: Enroll miner for the epoch (epoch_enroll)
        N-->>C: 200 ok, status accepted, fingerprint_passed
        C->>N: POST /epoch/enroll
    else refused
        N-->>C: 4xx with error and code
    end
```

Settlement of the epoch is a separate step; see
[epoch settlement](./epoch-settlement.md).

## 2. What miners send

The Linux reference miner builds this object for `POST /attest/submit`
(structure copied from `rustchain_linux_miner.py`; values are placeholders):

```json
{
  "miner": "<wallet>",
  "miner_id": "<miner id>",
  "nonce": "<nonce from /attest/challenge>",
  "report": {
    "nonce": "<same nonce>",
    "commitment": "<sha256 of nonce + wallet + entropy JSON>",
    "derived": {},
    "entropy_score": 0.0
  },
  "device": {
    "family": "...",
    "arch": "...",
    "model": "...",
    "cpu": "...",
    "cores": 0,
    "memory_gb": 0,
    "serial": null,
    "machine": "..."
  },
  "signals": {
    "macs": ["..."],
    "hostname": "..."
  },
  "fingerprint": {},
  "warthog": null
}
```

The miner then adds `signature` and `public_key` when it signs. The node
accepts two signing schemes: a signature over the canonical JSON of the whole
attestation, and an older four-field form (`miner_id|wallet|nonce|commitment`).

`fingerprint` holds the result of the client-side checks. The Linux miner's
`fingerprint_checks.py` runs six checks, keyed `clock_drift`, `cache_timing`,
`simd_identity`, `thermal_drift`, `instruction_jitter` and `anti_emulation`,
plus a ROM check on retro platforms. Each entry has the form
`{"passed": true, "data": {...}}`. The checks are described in
[hardware fingerprinting](../hardware-fingerprinting.md).

## 3. What the node does with a submission

In the order the handler applies them (read from `_submit_attestation_impl`;
this is a summary, not every branch):

1. **Shape.** The body must be a JSON object; `signature` and `public_key`
   must be strings when present.
2. **Signature.** When a signature is supplied it is verified, and the public
   key must match the wallet address.
3. **Rate limit** per client IP.
4. **Nonce.** The nonce must be one the node issued, unexpired, unused and,
   if it was bound at issue, submitted by the same miner.
5. **Hardware binding.** The hardware identity derived from the device and
   signal fields may be bound to one wallet only.
6. **Fingerprint evidence.** The node validates the submitted check data
   itself and does not rely on the client's `passed` flags. The outcome is
   returned as `fingerprint_passed`. A submission can be accepted with
   `fingerprint_passed: false`; such a miner is recorded but settles with
   zero weight (see [epoch settlement](./epoch-settlement.md)).
7. **Record and enroll.** The attestation is stored in `miner_attest_recent`
   and the miner is enrolled for the current epoch in `epoch_enroll`
   (`INSERT OR IGNORE`, so the first enrollment in an epoch stands).

### Responses

Success (HTTP 200) has these fields (from code):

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

Refusals have the shape `{"ok": false, "error": "...", "code": "..."}`:

| Situation | HTTP | `code` |
| --- | --- | --- |
| Body is not a JSON object | 400 | `INVALID_JSON_OBJECT` |
| Bad or missing signature | 400 | `INVALID_SIGNATURE`, `MISSING_SIGNATURE`, `INCOMPLETE_SIGNATURE` |
| Public key does not match the wallet | 400 | `PUBKEY_ADDRESS_MISMATCH` |
| No nonce | 400 | `MISSING_NONCE` |
| Nonce bound to another miner | 403 | `NONCE_IDENTITY_MISMATCH` |
| Nonce unknown, expired or already used | 409 | `CHALLENGE_INVALID`, `NONCE_REPLAY`, `INVALID_NONCE` |
| Hardware already bound to another wallet | 409 | `DUPLICATE_HARDWARE` |
| Hardware binding check failed | 409 | `HARDWARE_BINDING_FAILED` |
| Replayed fingerprint data | 409 | `REPLAY_ATTACK_BLOCKED` |
| Too many requests from one IP | 429 | `IP_RATE_LIMIT` |

The full list is in the [API reference](./api-reference.md#7-attestation).
None of these responses was captured from a live node for this document.

## 4. Nonce and replay handling

- `POST /attest/challenge` returns a random 64-hex-character nonce that
  expires after 300 seconds.
- If the challenge request names the miner (`miner` or `miner_id`), the nonce
  is bound to that identity and only that miner can use it.
- A nonce is accepted once. A second use is refused with `NONCE_REPLAY`.
- A node only knows the nonces it issued. A deployment with several nodes
  must send the submit to the node that issued the challenge, or share the
  nonce store (this is the note in the `get_challenge` docstring).
- Signed wallet transfers have their own replay protection: a per-wallet
  nonce that must increase, and a `chain_id` from `GET /network/info`.

## 5. How long an attestation counts

- Enrollment is per epoch (`epoch_enroll` has one row per epoch and miner).
- An attestation is treated as current for `ATTESTATION_TTL = 86400` seconds
  (24 hours), defined in `node/rip_200_round_robin_1cpu1vote.py`. A miner
  whose last attestation is older than that is not in the attested set.
- An earlier draft of this file gave a 20-minute window. No such value is in
  the node code.

## 6. Where this is in the code

| Concern | Location |
| --- | --- |
| Challenge, submit, enroll handlers | `node/rustchain_v2_integrated_v2.2.1_rip200.py` (`/attest/challenge`, `/attest/submit`, `/epoch/enroll`) |
| Attestation lifetime, reward weights | `node/rip_200_round_robin_1cpu1vote.py` |
| Settlement | `node/rewards_implementation_rip200.py` |
| Reference miner | `miners/linux/rustchain_linux_miner.py`, `miners/linux/fingerprint_checks.py` |

## 7. Further reading

- [Protocol overview](./overview.md)
- [Epoch settlement](./epoch-settlement.md)
- [Hardware fingerprinting](../hardware-fingerprinting.md)
- [API reference](./api-reference.md)
